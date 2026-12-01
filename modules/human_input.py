# -*- coding: utf-8 -*-
"""人类化触控注入层（Human Input / Anti-Detection）。

目标：把原来 Windows 端 `adb shell input tap/swipe`（走 Android InputManager，
会产生虚拟 deviceId、logcat 留痕、每次 fork `input` 进程）替换为 **root + sendevent**
内核级注入 —— 直接向触摸屏 /dev/input/eventX 写原始 evdev 事件，事件与真人手指完全一致
（同 deviceId / 同 source / 同内核输入路径），配合高斯点击偏移、随机反应延迟、贝塞尔滑动
轨迹、压力/触点面积随机波动，从行为层与注入层同时规避风控识别。

依赖：设备需能通过 `su`（KernelSU / Magisk）拿到 root；无 root 或触摸设备协议为 A 时
自动回退到 `input` 命令，保证原有功能不失效。
"""

import random
import re
import time

from adb_utils import run_adb

# ============================ 可调参数（按需改） ============================
CLICK_JITTER_SIGMA = 2.5      # 点击高斯偏移 σ（像素）
CLICK_JITTER_MAX = 8          # 点击偏移上限（像素，越界截断）
TAP_DWELL_MIN = 45            # 点击按压停留时间下限(ms)
TAP_DWELL_MAX = 100           # 点击按压停留时间上限(ms)
TAP_TOTAL_MIN = 160           # 拟人点击总时长下限(ms)：动作前延迟 + adb 往返 + 按压停留
TAP_TOTAL_MAX = 280           # 拟人点击总时长上限(ms)
ADB_RTT_EST_MS = 60           # adb 一次往返估计(ms)，从总时长里扣除（USB 约 40~90）
SWIPE_POINTS_MIN = 18         # 滑动采样点下限
SWIPE_POINTS_MAX = 42         # 滑动采样点上限
PRESSURE_BASE = 200           # 基础压力值（按设备 ABS_MT_PRESSURE 范围夹取）
PRESSURE_JITTER = 40          # 压力波动幅度
TOUCH_MAJOR_BASE = 22         # 触点主半径基准
TOUCH_MAJOR_JITTER = 8        # 触点主半径波动幅度

# ============================ evdev 事件码常量 ============================
ABS_MT_SLOT = 47            # 0x2f  协议B触点槽位选择
ABS_MT_TRACKING_ID = 57       # 0x39  协议B触点追踪ID
ABS_MT_POSITION_X = 53        # 0x35
ABS_MT_POSITION_Y = 54        # 0x36
ABS_MT_TOUCH_MAJOR = 48       # 0x30
ABS_MT_WIDTH_MAJOR = 50       # 0x32
ABS_MT_PRESSURE = 58          # 0x3a
BTN_TOUCH = 330               # 0x14a
TRACKING_ID_LIFT = 4294967295  # 0xffffffff = -1，抬手


class HumanInputMixin:
    """提供 tap / swipe / key 等人类化注入方法。

    需混入具备 `self.log`（LoggerMixin）与 `self.screen_sizes` 字典的类
    （本项目 VideoSwiperApp 已满足）。
    """

    # ---------------------------------------------------------------- 状态
    def _hi_state(self, serial):
        states = self.__dict__.setdefault("_hi_states", {})
        return states.setdefault(serial, {
            "root": None,        # None=未探测 / True / False
            "touch": None,       # 触摸设备参数 dict 或 None（None 也代表已探测但未识别）
            "tracking": 0,       # 递增的 tracking id
        })

    def _hi_log(self, serial, msg):
        try:
            self.log("%s %s" % (serial, msg))
        except Exception:
            pass

    # ------------------------------------------------------------- 探测
    def _hi_detect_root(self, serial):
        """探测该设备能否通过 su 拿到 root。

        成功永久缓存；失败只缓存 20 秒（过期允许重试），并在失败后做约 10 秒的重试，
        避免刚好撞上 adb tcpip 重启 adbd 的瞬时窗口被误判成「无 root」。
        """
        st = self._hi_state(serial)
        if st.get("root") is True:
            return True
        fail_ts = st.get("root_fail_ts")
        if fail_ts is not None and (time.time() - fail_ts) < 20:
            return False
        root = False
        deadline = time.time() + 10
        while time.time() < deadline:
            if self._hi_probe_root(serial):
                root = True
                break
            time.sleep(1.0)
        if root:
            st["root"] = True
            st.pop("root_fail_ts", None)
        else:
            st["root"] = False
            st["root_fail_ts"] = time.time()
        self._hi_log(serial, "root 探测: %s" % ("可用(su/KSU)" if root else "不可用，回退 input"))
        return root

    def _hi_probe_root(self, serial):
        """单次 root 探测：adb shell 本身已是 root，或 su 能提权，都算可用。"""
        code, out, _ = run_adb("-s", serial, "shell", "id", timeout=8)
        if code == 0 and re.search(r"uid=0", out):
            return True
        for probe in ("su -c id", "su 0 id", "su -c 'id'"):
            code, out, _ = run_adb("-s", serial, "shell", probe, timeout=8)
            if code == 0 and re.search(r"uid=0", out):
                return True
        return False

    _ABS_RE = re.compile(
        r"(ABS[A-Z0-9_]*)\s*:\s*value\s+(-?\d+),\s*min\s+(-?\d+),\s*max\s+(-?\d+)")

    def _parse_getevent(self, out):
        """解析 `getevent -pl` 输出，挑出最像触摸屏的设备。

        getevent 的写法：首行形如 `ABS (0003): ABS_X : value 0, min 0, max 17280`，
        续行只有 `ABS_Y : value 0, min 0, max ...`（没有 `ABS (0003):` 前缀）。
        所以不能按「冒号前半段 = 编码」来切（续行会丢编码），必须在每行里用正则
        找出所有 `ABSxxx : value .., min .., max ..`。
        """
        devices = []
        cur = None
        for line in out.splitlines():
            s = line.strip()
            m = re.match(r"add device \d+:\s*(/dev/input/event\d+)", s)
            if m:
                if cur:
                    devices.append(cur)
                cur = {"path": m.group(1), "name": "", "abs": {}, "direct": False}
                continue
            if cur is None:
                continue
            if s.startswith("name:"):
                cur["name"] = s.split(":", 1)[1].strip().strip('"')
                continue
            for am in self._ABS_RE.finditer(s):
                cur["abs"][am.group(1)] = (int(am.group(2)), int(am.group(3)), int(am.group(4)))
            if "INPUT_PROP_DIRECT" in s:
                cur["direct"] = True
        if cur:
            devices.append(cur)

        best, best_score = None, -1
        for d in devices:
            if "ABS_MT_POSITION_X" not in d["abs"] or "ABS_MT_POSITION_Y" not in d["abs"]:
                continue
            nm = (d["name"] or "").lower()
            score = 0
            if d.get("direct"):
                score += 10
            if any(k in nm for k in (
                    "touch", "ts", "synaptics", "fts", "goodix", "novatek",
                    "himax", "sec_touch", "tpd", "atmel", "cypress", "ilitek",
                    "focaltech", "mutto", "msm", "elan")):
                score += 5
            if any(k in nm for k in ("keyboard", "virtual", "pen", "stylus", "mouse", "mice")):
                score -= 20
            if score > best_score:
                best_score, best = score, d
        if best is None:
            return None
        xa = best["abs"]["ABS_MT_POSITION_X"]
        ya = best["abs"]["ABS_MT_POSITION_Y"]
        proto_b = "ABS_MT_TRACKING_ID" in best["abs"] or "ABS_MT_SLOT" in best["abs"]
        return {
            "path": best["path"],
            "name": best["name"],
            "x": (xa[1], xa[2]),       # (min, max)
            "y": (ya[1], ya[2]),
            "pressure": best["abs"].get("ABS_MT_PRESSURE"),          # 缺省 None
            "touch_major": best["abs"].get("ABS_MT_TOUCH_MAJOR"),    # 缺省 None
            "width_major": best["abs"].get("ABS_MT_WIDTH_MAJOR"),
            "has_slot": "ABS_MT_SLOT" in best["abs"],
            "proto_b": proto_b,
        }

    def _hi_detect_touch(self, serial):
        """探测触摸屏 evdev 设备与参数。

        成功缓存；失败只缓存 20 秒（过期重试），并做约 6 秒重试，避开 adbd 重启窗口。
        """
        st = self._hi_state(serial)
        if st.get("touch") is not None:
            return st["touch"]
        fail_ts = st.get("touch_fail_ts")
        if fail_ts is not None and (time.time() - fail_ts) < 20:
            return None
        dev = None
        deadline = time.time() + 6
        while time.time() < deadline:
            code, out, _ = run_adb("-s", serial, "shell", "getevent -pl", timeout=10)
            if code == 0 and out:
                dev = self._parse_getevent(out)
                if dev:
                    break
            time.sleep(1.0)
        if dev:
            st["touch"] = dev
            st.pop("touch_fail_ts", None)
            self._hi_log(serial, "触摸设备: %s (协议%s, X %d-%d, Y %d-%d)" % (
                dev["path"], "B" if dev.get("proto_b") else "A",
                dev["x"][0], dev["x"][1], dev["y"][0], dev["y"][1]))
        else:
            st["touch"] = None
            st["touch_fail_ts"] = time.time()
            self._hi_log(serial, "未识别触摸屏设备，回退 input")
        return dev

    def _hi_use_sendevent(self, serial):
        """是否可用 sendevent：需 root + 识别到协议B触摸屏。"""
        if not self._hi_detect_root(serial):
            return False
        dev = self._hi_detect_touch(serial)
        return bool(dev and dev.get("proto_b"))

    def _hi_report_backend(self, serial):
        """后台探测并记录该设备的注入后端，让用户一眼看到是否用上了 root shell。
        探测在 daemon 线程里做，不阻塞 UI；结果缓存，首次注入时直接复用。"""
        import threading

        def _run():
            try:
                if self._hi_use_sendevent(serial):
                    self._hi_log(serial, "注入后端: root + sendevent（内核级，已启用）")
                else:
                    self._hi_log(serial, "注入后端: input（未检测到可用 root/触摸设备，回退）")
            except Exception:
                pass
        threading.Thread(target=_run, daemon=True).start()

    # ------------------------------------------------------------- 工具
    def _hi_jitter(self, sigma, cap):
        """高斯抖动，截断到 [-cap, cap]，返回 float。"""
        v = random.gauss(0, sigma)
        return max(-cap, min(cap, v))

    def _hi_pressure(self, dev):
        lo, hi = dev["pressure"][1], dev["pressure"][2]
        base = min(hi, max(lo, PRESSURE_BASE))
        return max(lo, min(hi, base + random.randint(-PRESSURE_JITTER, PRESSURE_JITTER)))

    def _hi_touch_major(self, dev):
        lo, hi = dev["touch_major"][1], dev["touch_major"][2]
        base = min(hi, max(lo, TOUCH_MAJOR_BASE))
        return max(lo, min(hi, base + random.randint(-TOUCH_MAJOR_JITTER, TOUCH_MAJOR_JITTER)))

    def _hi_exec(self, serial, cmds_str, timeout=25):
        """在设备端用单条 `su -c '...'` 执行 sendevent 序列，返回 (ok, err)。"""
        code, out, err = run_adb("-s", serial, "shell",
                                 "su -c '%s'" % cmds_str, timeout=timeout)
        return code == 0, (err or out or "").strip()

    def _hi_next_tid(self, st):
        st["tracking"] = (st["tracking"] + 1) % 65535 or 1
        return st["tracking"]

    # ------------------------------------------------------------- 事件序列
    def _hi_tap_sendevent(self, serial, st, dev, x, y, dwell_ms=None):
        w, h = self.screen_sizes.get(serial, (1080, 2400))
        dx = dev["x"][0] + (x / max(1, w)) * (dev["x"][1] - dev["x"][0])
        dy = dev["y"][0] + (y / max(1, h)) * (dev["y"][1] - dev["y"][0])
        dx, dy = int(round(dx)), int(round(dy))
        tid = self._hi_next_tid(st)
        if dwell_ms is None:
            dwell_ms = random.uniform(TAP_DWELL_MIN, TAP_DWELL_MAX)
        dwell = dwell_ms / 1000.0
        P = dev["path"]
        c = []
        # 按下
        if dev.get("has_slot"):
            c.append("sendevent %s 3 %d 0" % (P, ABS_MT_SLOT))
        c.append("sendevent %s 3 %d %d" % (P, ABS_MT_TRACKING_ID, tid))
        c.append("sendevent %s 3 %d %d" % (P, ABS_MT_POSITION_X, dx))
        c.append("sendevent %s 3 %d %d" % (P, ABS_MT_POSITION_Y, dy))
        if dev.get("touch_major") and dev["touch_major"][2] > 0:
            c.append("sendevent %s 3 %d %d" % (P, ABS_MT_TOUCH_MAJOR, self._hi_touch_major(dev)))
        if dev.get("pressure") and dev["pressure"][2] > 0:
            c.append("sendevent %s 3 %d %d" % (P, ABS_MT_PRESSURE, self._hi_pressure(dev)))
        c.append("sendevent %s 1 %d 1" % (P, BTN_TOUCH))
        c.append("sendevent %s 0 0 0" % P)
        # 按压停留（真人点击不是零时长）
        if dwell >= 0.005:
            c.append("sleep %.3f" % dwell)
        # 抬手
        c.append("sendevent %s 3 %d %d" % (P, ABS_MT_TRACKING_ID, TRACKING_ID_LIFT))
        c.append("sendevent %s 1 %d 0" % (P, BTN_TOUCH))
        c.append("sendevent %s 0 0 0" % P)
        return "; ".join(c)

    def _hi_bezier_path(self, x1, y1, x2, y2, n):
        """三次贝塞尔弧线轨迹 + smoothstep 缓动，模拟手指弧线滑动。"""
        dx, dy = x2 - x1, y2 - y1
        dist = (dx * dx + dy * dy) ** 0.5 or 1.0
        px, py = -dy / dist, dx / dist          # 垂直方向
        arc = random.uniform(-1, 1) * min(120.0, dist * 0.18)
        p0 = (x1, y1)
        p3 = (x2, y2)
        p1 = (x1 + dx * 0.25 + px * arc, y1 + dy * 0.25 + py * arc)
        p2 = (x1 + dx * 0.75 + px * arc, y1 + dy * 0.75 + py * arc)
        pts = []
        for i in range(n):
            t = i / (n - 1)
            te = t * t * (3 - 2 * t)            # smoothstep 缓动
            u = 1 - te
            x = u**3 * p0[0] + 3 * u * u * te * p1[0] + 3 * u * te * te * p2[0] + te**3 * p3[0]
            y = u**3 * p0[1] + 3 * u * u * te * p1[1] + 3 * u * te * te * p2[1] + te**3 * p3[1]
            pts.append((int(round(x)), int(round(y))))
        return pts

    def _hi_swipe_sendevent(self, serial, st, dev, x1, y1, x2, y2, dur_ms):
        n = random.randint(SWIPE_POINTS_MIN, SWIPE_POINTS_MAX)
        pts = self._hi_bezier_path(x1, y1, x2, y2, n)
        w, h = self.screen_sizes.get(serial, (1080, 2400))
        P = dev["path"]
        tid = self._hi_next_tid(st)
        step_sleep = max(0.006, dur_ms / 1000.0 / n)

        def _map(x, y):
            dx = dev["x"][0] + (x / max(1, w)) * (dev["x"][1] - dev["x"][0])
            dy = dev["y"][0] + (y / max(1, h)) * (dev["y"][1] - dev["y"][0])
            return int(round(dx)), int(round(dy))

        c = []
        sx, sy = _map(pts[0][0], pts[0][1])
        if dev.get("has_slot"):
            c.append("sendevent %s 3 %d 0" % (P, ABS_MT_SLOT))
        c.append("sendevent %s 3 %d %d" % (P, ABS_MT_TRACKING_ID, tid))
        c.append("sendevent %s 3 %d %d" % (P, ABS_MT_POSITION_X, sx))
        c.append("sendevent %s 3 %d %d" % (P, ABS_MT_POSITION_Y, sy))
        if dev.get("touch_major") and dev["touch_major"][2] > 0:
            c.append("sendevent %s 3 %d %d" % (P, ABS_MT_TOUCH_MAJOR, self._hi_touch_major(dev)))
        if dev.get("pressure") and dev["pressure"][2] > 0:
            c.append("sendevent %s 3 %d %d" % (P, ABS_MT_PRESSURE, self._hi_pressure(dev)))
        c.append("sendevent %s 1 %d 1" % (P, BTN_TOUCH))
        c.append("sendevent %s 0 0 0" % P)
        for px, py in pts[1:]:
            mx, my = _map(px, py)
            c.append("sendevent %s 3 %d %d" % (P, ABS_MT_POSITION_X, mx))
            c.append("sendevent %s 3 %d %d" % (P, ABS_MT_POSITION_Y, my))
            if random.random() < 0.3 and dev.get("pressure") and dev["pressure"][2] > 0:
                c.append("sendevent %s 3 %d %d" % (P, ABS_MT_PRESSURE, self._hi_pressure(dev)))
            c.append("sendevent %s 0 0 0" % P)
            c.append("sleep %.4f" % step_sleep)
        c.append("sendevent %s 3 %d %d" % (P, ABS_MT_TRACKING_ID, TRACKING_ID_LIFT))
        c.append("sendevent %s 1 %d 0" % (P, BTN_TOUCH))
        c.append("sendevent %s 0 0 0" % P)
        return "; ".join(c)

    # ------------------------------------------------------------- 对外接口
    def _hi_tap(self, serial, x, y):
        """人类化点击：目标 + 高斯偏移 + 拟真总时长(160~280ms) + 按压停留。返回 (ok, err)。

        拟人总时长 = 动作前延迟 + adb 往返 + 按压停留；先随机定下总时长与按压停留，
        再从总时长里扣掉「按压停留 + adb 往返估计」得到动作前延迟，保证整体不超目标区间。
        """
        total_ms = random.uniform(TAP_TOTAL_MIN, TAP_TOTAL_MAX)   # 160~280
        dwell_ms = random.uniform(TAP_DWELL_MIN, TAP_DWELL_MAX)    # 45~100
        pre_ms = max(0.0, total_ms - dwell_ms - ADB_RTT_EST_MS)
        if pre_ms > 0:
            time.sleep(pre_ms / 1000.0)
        jx = int(round(self._hi_jitter(CLICK_JITTER_SIGMA, CLICK_JITTER_MAX)))
        jy = int(round(self._hi_jitter(CLICK_JITTER_SIGMA, CLICK_JITTER_MAX)))
        tx, ty = int(x) + jx, int(y) + jy
        if self._hi_use_sendevent(serial):
            st = self._hi_state(serial)
            cmds = self._hi_tap_sendevent(serial, st, st["touch"], tx, ty, dwell_ms=dwell_ms)
            ok, err = self._hi_exec(serial, cmds)
            if ok:
                return True, ""
            # 失败回退 input
        code, _, err = run_adb("-s", serial, "shell",
                               "input tap %d %d" % (tx, ty), timeout=15)
        return code == 0, err

    def _hi_swipe_points(self, serial, x1, y1, x2, y2, dur_ms):
        """人类化滑动：起终点偏移 + 贝塞尔弧线 + 变速采样。返回 (ok, err)。"""
        j = CLICK_JITTER_MAX
        x1 = x1 + self._hi_jitter(CLICK_JITTER_SIGMA, j)
        y1 = y1 + self._hi_jitter(CLICK_JITTER_SIGMA, j)
        x2 = x2 + self._hi_jitter(CLICK_JITTER_SIGMA, j)
        y2 = y2 + self._hi_jitter(CLICK_JITTER_SIGMA, j)
        if self._hi_use_sendevent(serial):
            st = self._hi_state(serial)
            cmds = self._hi_swipe_sendevent(serial, st, st["touch"],
                                            x1, y1, x2, y2, dur_ms)
            ok, err = self._hi_exec(serial, cmds, timeout=30)
            if ok:
                return True, ""
        code, _, err = run_adb("-s", serial, "shell",
                               "input swipe %d %d %d %d %d"
                               % (int(x1), int(y1), int(x2), int(y2), int(dur_ms)),
                               timeout=20)
        return code == 0, err

    def _hi_key(self, serial, code, timeout=15):
        """按键事件（返回/唤醒/解锁）。返回 (ok, err)。"""
        c, _, err = run_adb("-s", serial, "shell", "input keyevent %d" % code, timeout=timeout)
        return c == 0, err
