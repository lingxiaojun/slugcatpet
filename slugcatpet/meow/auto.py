"""自动喵：按情境自己叫，以及两只猫面对面互相叫。

开关在设置「交互 → 猫会随机喵喵叫」。所有声音都走 MeowService.meow，不另建音源；
自动喵不扣肺里的空气，避免随机把自己淹死。
"""

from __future__ import annotations

import math
import random
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer

from .. import tuning

if TYPE_CHECKING:
    from . import MeowService

TICK_MS = 500

GLOBAL_GAP = (8.0, 12.0)  # 两次自动喵之间至少隔这么久
CAT_GAP = (20.0, 30.0)  # 同一只猫两次自动喵之间
MANUAL_GAP = 3.0  # 手动喵之后这么久内不自动
GRAB_GAP = 10.0  # 抓起/拎醒后，其他自动喵的冷却（抓本身不限）
WAKE_GAP = 60.0  # 自然醒
RAIN_GAP = 30.0  # 雨停
HUNGER_MIN_S = 45.0  # 完全饿
HUNGER_MAX_S = 120.0  # 完全饱
HUNGER_JITTER_S = 20.0  # 让猫不会按整点叫
HUNGER_DEFER_S = (10.0, 20.0)  # 首次、顺延、重试都用这个范围

DUET_DIST = 160.0  # 面对面判定距离
DUET_PAIR_GAP = (120.0, 180.0)  # 同一对猫两次互动
DUET_BUSY_S = 2.5  # 一次互动期间两只猫别接别的自动喵
DUET_REPLY_DELAY = (0.5, 1.0)  # 对面回应延迟
WAKE_DELAY_MS = 500  # 自然醒后等起身
RAIN_DELAY_MS = 500  # 雨停后等一拍

SHORT_WAKE = 0.75
SHORT_RAIN = 0.6
SHORT_DUET = 0.7
SHORT_REPLY = 0.8
SHORT_HUNGER = 0.3
SHORT_GRAB = 0.8


def _pair_key(a, b):
    return (a.id, b.id) if a.id < b.id else (b.id, a.id)


class AutoMeow(QObject):
    def __init__(self, service: MeowService):
        super().__init__(service)
        self._service = service
        self._win = service._win
        self._rng = random.Random()
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick)
        self._enabled = False
        self._gen = 0  # 关掉再打开时让旧的延迟回调失效
        self._next_auto = 0.0
        self._busy_until = 0.0
        self._next_hunger: dict[str, float] = {}
        self._next_cat: dict[str, float] = {}
        self._next_pair: dict[tuple[str, str], float] = {}
        self._busy_cats: dict[str, float] = {}
        self._wake_suppress: dict[str, float] = {}
        self._prev_sleeping: dict[str, bool] = {}
        self._prev_rain: bool | None = None
        self._timer.start()

    # 状态

    def _available(self) -> bool:
        w = self._win
        return bool(
            w.cfg_random_meow
            and self._service.has_sounds
            and not self._service._muted()
            and not w._freeze
            and w.isVisible()
            and not w.env_hidden
        )

    def _can_meow(self, pet, *, allow_sleeping: bool = False, ignore_grab: bool = False) -> bool:
        if pet not in self._win.pets:
            return False
        b = getattr(pet, "body", None)
        if b is None or b.dead or b.stun > 0:
            return False
        if b.sleeping and not allow_sleeping:
            return False
        if getattr(pet, "controlled", False) or getattr(pet, "held", None) is not None:
            return False
        beh = getattr(pet, "behavior", None)
        if beh is None or beh.blocks_interaction():
            return False
        if not ignore_grab and beh.grab.active:
            return False
        return True

    def _update_prev(self) -> None:
        self._prev_rain = bool(self._win.rain_on)
        self._prev_sleeping = {
            p.id: bool(p.body.sleeping) for p in self._win.pets if getattr(p, "body", None) is not None
        }

    def _reset(self) -> None:
        now = time.monotonic()
        self._gen += 1
        self._next_auto = now + 3.0
        self._busy_until = 0.0
        self._next_cat.clear()
        self._next_pair.clear()
        self._busy_cats.clear()
        self._wake_suppress.clear()
        self._next_hunger = {
            p.id: now + self._rng.uniform(*HUNGER_DEFER_S)
            for p in self._win.pets
            if getattr(p, "body", None) is not None
        }
        self._update_prev()

    def _prune(self) -> None:
        ids = {p.id for p in self._win.pets}
        for table in (self._next_hunger, self._next_cat, self._busy_cats, self._wake_suppress):
            for key in list(table):
                if key not in ids:
                    table.pop(key, None)
        for key in list(self._next_pair):
            if key[0] not in ids or key[1] not in ids:
                self._next_pair.pop(key, None)

    # 主循环

    def _tick(self) -> None:
        w = self._win
        if not w.cfg_random_meow:
            if self._enabled:
                self._enabled = False
                self._gen += 1
            self._update_prev()
            return
        if not self._enabled:
            self._enabled = True
            self._reset()
        if not self._available():
            self._update_prev()
            return

        now = time.monotonic()
        gen = self._gen
        scheduled = False

        rain_on = bool(w.rain_on)
        if self._prev_rain is True and not rain_on:
            QTimer.singleShot(RAIN_DELAY_MS, lambda: self._rain_meow(gen))
            scheduled = True

        for pet in list(w.pets):
            was = self._prev_sleeping.get(pet.id)
            sleeping = bool(pet.body.sleeping)
            if was is True and not sleeping and self._schedule_wake(pet, gen):
                scheduled = True

        self._update_prev()
        self._prune()
        if scheduled:
            self._busy_until = max(self._busy_until, now + 1.2)
            return
        if now < self._busy_until:
            return
        if now - self._service._last_meow_at < MANUAL_GAP:
            return
        if now < self._next_auto:
            return

        self._try_duet(now)
        if self._busy_until > now:
            return
        self._try_hunger(now)

    def _do_meow(
        self,
        pet,
        short: bool,
        *,
        bypass_global: bool = False,
        allow_sleeping: bool = False,
        ignore_grab: bool = False,
        ignore_cat_gap: bool = False,
    ) -> bool:
        if not self._available():
            return False
        if not self._can_meow(pet, allow_sleeping=allow_sleeping, ignore_grab=ignore_grab):
            return False
        now = time.monotonic()
        if not bypass_global:
            if now < self._next_auto:
                return False
            if now - self._service._last_meow_at < MANUAL_GAP:
                return False
        if not ignore_cat_gap and now < self._next_cat.get(pet.id, 0.0):
            return False
        self._service.meow(pet, short, drain_air=False)
        self._next_auto = now + self._rng.uniform(*GLOBAL_GAP)
        return True

    # 拎起 / 拎醒

    def on_grab(self, pet, was_sleeping: bool) -> None:
        """每次抓起/点击都叫；这里不查抓取冷却，抓取本身也不占用全局冷却。"""
        if not self._available() or not self._can_meow(pet, allow_sleeping=was_sleeping, ignore_grab=True):
            return
        now = time.monotonic()
        short = False if was_sleeping else self._rng.random() < SHORT_GRAB
        if not self._do_meow(
            pet,
            short,
            bypass_global=True,
            allow_sleeping=was_sleeping,
            ignore_grab=True,
            ignore_cat_gap=True,
        ):
            return
        self._next_cat[pet.id] = now + GRAB_GAP
        if was_sleeping:
            self._wake_suppress[pet.id] = now + 5.0
            self._prev_sleeping[pet.id] = False

    # 自然醒

    def _schedule_wake(self, pet, gen: int) -> bool:
        now = time.monotonic()
        if now < self._wake_suppress.get(pet.id, 0.0):
            return False
        if not self._can_meow(pet):
            return False
        QTimer.singleShot(WAKE_DELAY_MS, lambda: self._wake_meow(pet, gen))
        return True

    def _wake_meow(self, pet, gen: int) -> None:
        if gen != self._gen or not self._available() or not self._can_meow(pet):
            return
        now = time.monotonic()
        if now < self._wake_suppress.get(pet.id, 0.0):
            return
        if now < self._busy_cats.get(pet.id, 0.0):
            return
        if not self._do_meow(pet, self._rng.random() < SHORT_WAKE):
            return
        self._next_cat[pet.id] = now + WAKE_GAP

    # 雨停

    def _rain_meow(self, gen: int) -> None:
        if gen != self._gen or not self._available() or self._win.rain_on:
            return
        now = time.monotonic()
        if now < self._next_auto:
            return
        if now - self._service._last_meow_at < MANUAL_GAP:
            return
        cats = [
            p
            for p in self._win.pets
            if now >= self._busy_cats.get(p.id, 0.0)
            and now >= self._next_cat.get(p.id, 0.0)
            and self._can_meow(p)
        ]
        if not cats:
            return
        pet = self._rng.choice(cats)
        if not self._do_meow(pet, self._rng.random() < SHORT_RAIN):
            return
        self._next_cat[pet.id] = now + RAIN_GAP

    # 饱食度

    @staticmethod
    def _fullness(pet) -> float:
        # 以这只猫自己的 food_max 为满值；不同猫的满值不一样，不能写死 5。
        b = pet.body
        food = float(b.food) + float(getattr(b, "food_q", 0)) / 4.0
        return max(0.0, min(1.0, food / max(1.0, float(b.food_max))))

    def _hunger_interval(self, pet) -> float:
        base = HUNGER_MIN_S + (HUNGER_MAX_S - HUNGER_MIN_S) * self._fullness(pet)
        return base + self._rng.uniform(0.0, HUNGER_JITTER_S)

    def _try_hunger(self, now: float) -> None:
        for pet in self._rng.sample(self._win.pets, k=len(self._win.pets)):
            if getattr(pet, "body", None) is None:
                continue
            next_at = self._next_hunger.get(pet.id)
            if next_at is None:
                self._next_hunger[pet.id] = now + self._rng.uniform(*HUNGER_DEFER_S)
                continue
            if now < next_at:
                continue
            if pet.body.sleeping:
                self._next_hunger[pet.id] = now + self._rng.uniform(*HUNGER_DEFER_S)
                continue
            if not self._can_meow(pet):
                self._next_hunger[pet.id] = now + self._rng.uniform(*HUNGER_DEFER_S)
                continue
            if now < self._busy_cats.get(pet.id, 0.0):
                self._next_hunger[pet.id] = now + self._rng.uniform(*HUNGER_DEFER_S)
                continue
            if not self._do_meow(pet, self._rng.random() < SHORT_HUNGER):
                self._next_hunger[pet.id] = now + self._rng.uniform(*HUNGER_DEFER_S)
                continue
            self._next_hunger[pet.id] = now + self._hunger_interval(pet)
            self._next_cat[pet.id] = now + self._rng.uniform(*CAT_GAP)

    # 面对面互相叫

    def _bond(self, a, b) -> float:
        return self._win.social.bond(a, b)

    @staticmethod
    def _facing_each_other(a, b) -> bool:
        ca, cb = a.body.chunk0, b.body.chunk0
        dx = cb.x - ca.x
        if abs(dx) < 0.5:
            return False
        if a.body.facing * dx <= 0.0 or b.body.facing * -dx <= 0.0:
            return False
        if abs(a.body.chunk1.y - b.body.chunk1.y) > tuning.FLOOR_SAME_DY:
            return False
        return math.hypot(dx, cb.y - ca.y) <= DUET_DIST

    def _try_duet(self, now: float) -> None:
        pets = [
            p
            for p in self._win.pets
            if now >= self._busy_cats.get(p.id, 0.0)
            and now >= self._next_cat.get(p.id, 0.0)
            and self._can_meow(p)
        ]
        pairs = []
        for i, a in enumerate(pets):
            for b in pets[i + 1 :]:
                key = _pair_key(a, b)
                if now < self._next_pair.get(key, 0.0):
                    continue
                if self._bond(a, b) < 0.0:
                    continue
                if self._facing_each_other(a, b):
                    pairs.append((a, b))
        if not pairs:
            return
        a, b = self._rng.choice(pairs)
        initiator, reply_to = (a, b) if self._rng.random() < 0.5 else (b, a)
        if not self._do_meow(initiator, self._rng.random() < SHORT_DUET):
            return
        key = _pair_key(a, b)
        self._next_pair[key] = now + self._rng.uniform(*DUET_PAIR_GAP)
        self._busy_cats[a.id] = now + DUET_BUSY_S
        self._busy_cats[b.id] = now + DUET_BUSY_S
        self._next_cat[initiator.id] = now + self._rng.uniform(*CAT_GAP)
        self._busy_until = now + 1.2
        delay = self._rng.uniform(*DUET_REPLY_DELAY)
        gen = self._gen
        QTimer.singleShot(int(delay * 1000), lambda: self._duet_reply(a, b, reply_to, gen))

    def _duet_reply(self, a, b, reply_to, gen: int) -> None:
        if gen != self._gen or not self._available():
            return
        if not self._can_meow(a) or not self._can_meow(b):
            return
        if not self._facing_each_other(a, b):
            return
        now = time.monotonic()
        if not self._do_meow(reply_to, self._rng.random() < SHORT_REPLY, bypass_global=True):
            return
        self._win.social.bonds.nudge(a, b, tuning.BOND_MEOW_GAIN)
        self._next_cat[a.id] = now + self._rng.uniform(*CAT_GAP)
        self._next_cat[b.id] = now + self._rng.uniform(*CAT_GAP)
        self._busy_cats[a.id] = now + 1.5
        self._busy_cats[b.id] = now + 1.5
        self._busy_until = now + 1.0
