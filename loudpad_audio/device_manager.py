"""Безопасное управление устройством записи Windows по умолчанию.

Реализует сценарий «сохранить исходные → переключить на виртуальный микрофон →
восстановить при выходе», включая аварийное восстановление после падения:

  * сохраняются endpoint ID всех трёх ролей: Console (0), Multimedia (1),
    Communications (2), а не отображаемые имена;
  * состояние сессии пишется в отдельный файл (device_session.json) ДО смены
    устройств; при штатном выходе файл удаляется только после успешного
    восстановления;
  * при следующем запуске, если файл остался от завершившегося процесса и
    Windows всё ещё указывает на виртуальный микрофон, прежние устройства
    возвращаются автоматически; если пользователь успел выбрать другое
    устройство вручную — оно не трогается;
  * при восстановлении роль, которую пользователь сменил вручную во время
    работы LoudPad (текущий default != наш виртуальный endpoint), не
    перезаписывается;
  * если прежнее устройство отключено/удалено, оно не заменяется случайным:
    возвращается понятная ошибка, а незавершённые роли остаются в файле
    сессии для ручного повтора;
  * повторный запуск не сохраняет виртуальный кабель как «прежний» микрофон.

Модуль не зависит от Core Audio напрямую: backend передаётся снаружи
(в loudpad.py его роль выполняет обёртка над уже существующими COM-функциями).
"""

from __future__ import annotations

import ctypes
import json
import os
import time

ROLE_KEYS = ("console", "multimedia", "communications")
ROLE_IDS = (0, 1, 2)


def pid_alive(pid: int) -> bool:
    """Проверяет, существует ли процесс с данным PID (Windows)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                kernel32.CloseHandle(handle)
                return True
            err = ctypes.get_last_error()
            # 5 = ERROR_ACCESS_DENIED: процесс есть, но недоступен для запроса.
            return err == 5
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class DeviceSessionManager:
    def __init__(self, backend, state_path: str, pid_check=None):
        self.backend = backend
        self.state_path = state_path
        self._pid_alive = pid_check or pid_alive
        self.session: dict | None = None
        self.last_message = ""

    # ------------------------------------------------------------------
    # Файл сессии
    # ------------------------------------------------------------------
    def _read_state(self) -> dict | None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        prev = data.get("previous")
        if not isinstance(prev, dict):
            return None
        clean_prev = {}
        for key in ("0", "1", "2"):
            value = prev.get(key)
            if isinstance(value, str) and value:
                clean_prev[key] = value
        data["previous"] = clean_prev
        return data

    def _write_state(self, session: dict):
        tmp = self.state_path + ".tmp"
        try:
            parent = os.path.dirname(os.path.abspath(self.state_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(session, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_path)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    def _clear_state(self):
        self.session = None
        try:
            if os.path.exists(self.state_path):
                os.remove(self.state_path)
        except Exception:
            pass

    def _store_session(self, session: dict):
        self.session = session
        self._write_state(session)

    # ------------------------------------------------------------------
    # Информация
    # ------------------------------------------------------------------
    def has_session(self) -> bool:
        session = self.session
        if session is None:
            session = self._read_state()
            self.session = session
        return bool(session and session.get("previous"))

    def previous_summary(self) -> dict:
        """Прежние устройства в старом формате pads.json (console/comms)."""
        session = self.session or self._read_state()
        if not session:
            return {}
        prev = session.get("previous") or {}
        out = {}
        if prev.get("0"):
            out["console"] = prev["0"]
        if prev.get("2"):
            out["comms"] = prev["2"]
        return out

    def virtual_name(self) -> str:
        session = self.session or self._read_state()
        return str(session.get("virtual_name", "")) if session else ""

    def current_defaults(self) -> dict:
        return {role: self.backend.get_default_capture(role) for role in ROLE_IDS}

    # ------------------------------------------------------------------
    # Переключение на виртуальный микрофон
    # ------------------------------------------------------------------
    def apply(self, virtual_id: str, virtual_name: str = "",
              fallback_previous: dict | None = None):
        """Назначает virtual_id устройством записи по умолчанию для всех ролей."""
        if not virtual_id:
            return False, "Виртуальный микрофон не выбран."
        fallback_previous = fallback_previous if isinstance(fallback_previous, dict) else {}

        existing = self._read_state()
        self.session = existing
        # Активная сессия с другим виртуальным устройством — сначала корректно
        # возвращаем прежние устройства, затем начинаем новую сессию.
        if existing and existing.get("previous") and existing.get("virtual_id") != virtual_id:
            self.restore()
            existing = self._read_state()
            self.session = existing

        try:
            cur = self.current_defaults()
        except Exception as exc:
            return False, f"Не удалось прочитать текущие устройства записи: {exc}"

        if existing and existing.get("virtual_id") == virtual_id and existing.get("previous"):
            # Та же сессия (повторное применение): прежние устройства не перезаписываем.
            session = dict(existing)
            session["pid"] = os.getpid()
            session["virtual_name"] = virtual_name or session.get("virtual_name", "")
            self._store_session(session)
        else:
            prev = {}
            for role in ROLE_IDS:
                cid = cur.get(role)
                if cid and cid != virtual_id:
                    prev[str(role)] = cid
                    continue
                # Роль уже указывает на виртуальный endpoint или пуста: пробуем
                # взять прежнее устройство из старой конфигурации 1.1.0, но
                # никогда не сохраняем сам виртуальный кабель как «прежний».
                fb = fallback_previous.get("console" if role in (0, 1) else "comms")
                if isinstance(fb, str) and fb and fb != virtual_id:
                    prev[str(role)] = fb
            if not prev:
                # Пользователь уже использовал виртуальный микрофон как основной:
                # возвращать при выходе нечего, сессию не создаём.
                self._clear_state()
                if all(cur.get(role) == virtual_id for role in ROLE_IDS):
                    return True, "Виртуальный микрофон уже выбран устройством записи Windows по умолчанию."
                try:
                    self.backend.set_default_capture(virtual_id, ROLE_IDS)
                except Exception as exc:
                    return False, f"Не удалось сменить микрофон по умолчанию: {exc}"
                return True, "Микрофон Windows по умолчанию — «" + (virtual_name or "виртуальный кабель") + "»."
            session = {
                "version": 1,
                "pid": os.getpid(),
                "started_at": time.time(),
                "virtual_id": virtual_id,
                "virtual_name": virtual_name or "",
                "previous": prev,
            }
            # Сначала фиксируем сессию на диске — защита от падения на следующем шаге.
            self._store_session(session)

        try:
            self.backend.set_default_capture(virtual_id, ROLE_IDS)
        except Exception as exc:
            error_msg = f"Не удалось сменить микрофон по умолчанию: {exc}"
            rb_ok, _rb_msg = self.restore()
            self.last_message = error_msg
            return False, error_msg + ("" if rb_ok else " (откат выполнен не полностью)")

        self.last_message = (
            "Микрофон Windows по умолчанию — «" + (virtual_name or "виртуальный кабель") + "»."
        )
        return True, self.last_message

    # ------------------------------------------------------------------
    # Восстановление прежних устройств
    # ------------------------------------------------------------------
    def restore(self, force: bool = False):
        """Возвращает прежние устройства записи. Возвращает (ok, сообщение)."""
        session = self._read_state() or self.session
        self.session = session
        if not session or not session.get("previous"):
            self._clear_state()
            return True, "Прежний микрофон восстанавливать не требуется."
        prev = dict(session.get("previous") or {})
        vid = session.get("virtual_id")
        try:
            cur = self.current_defaults()
            endpoints = {eid: name for eid, name in self.backend.list_capture_endpoints()}
        except Exception as exc:
            return False, f"Не удалось прочитать устройства записи Windows: {exc}"

        targets: dict[str, list[int]] = {}
        pending_prev: dict[str, str] = {}
        missing_names: list[str] = []
        skipped_manual = []
        restored_roles: list[int] = []

        for role in ROLE_IDS:
            key = str(role)
            target = prev.get(key)
            if not target:
                continue
            cid = cur.get(role)
            if cid != vid:
                # Роль уже не указывает на наш виртуальный микрофон: либо
                # пользователь сменил устройство вручную (не трогаем!), либо
                # она уже была восстановлена ранее.
                if cid == target:
                    restored_roles.append(role)
                else:
                    skipped_manual.append(role)
                continue
            if target not in endpoints:
                pending_prev[key] = target
                missing_names.append(target)
                continue
            targets.setdefault(target, []).append(role)

        errors = []
        for target, roles in targets.items():
            try:
                self.backend.set_default_capture(target, tuple(roles))
                restored_roles.extend(roles)
            except Exception as exc:
                errors.append(str(exc))
                for role in roles:
                    pending_prev[str(role)] = prev[str(role)]

        if pending_prev:
            if pending_prev != prev:
                session = dict(session)
                session["previous"] = pending_prev
                self._store_session(session)
            else:
                self.session = session
                self._write_state(session)
            parts = []
            if missing_names:
                parts.append("устройство не найдено среди активных устройств записи")
            if errors:
                parts.append("ошибка Windows: " + "; ".join(errors))
            detail = "; ".join(parts) if parts else "неизвестная ошибка"
            msg = (
                "Не удалось вернуть прежний микрофон: " + detail + ". "
                "Подключите устройство и нажмите «Вернуть прежний микрофон Windows» ещё раз."
            )
            self.last_message = msg
            return False, msg

        self._clear_state()
        if skipped_manual and not restored_roles:
            msg = "Микрофон Windows не изменялся: вы уже выбрали другое устройство вручную."
        elif skipped_manual:
            msg = "Прежний микрофон восстановлен; устройства, выбранные вами вручную, не тронуты."
        else:
            msg = "Прежний микрофон Windows восстановлен."
        self.last_message = msg
        return True, msg

    def discard(self):
        """Забывает сохранённую сессию (устройства Windows не меняются)."""
        self._clear_state()
        self.last_message = "Сохранённая сессия смены микрофона сброшена."
        return self.last_message

    # ------------------------------------------------------------------
    # Аварийное восстановление при запуске
    # ------------------------------------------------------------------
    def recover_stale_session(self) -> dict:
        """Вызывается при запуске. Возвращает {"status", "message"}."""
        session = self._read_state()
        self.session = session
        if not session or not session.get("previous"):
            if session is not None:
                self._clear_state()
            return {"status": "none", "message": ""}

        pid = session.get("pid")
        try:
            pid = int(pid) if pid is not None else None
        except (TypeError, ValueError):
            pid = None
        if pid and pid != os.getpid() and self._pid_alive(pid):
            return {
                "status": "active-other",
                "message": "Предыдущая сессия LoudPad ещё выполняется — восстановление микрофона отложено.",
            }

        vid = session.get("virtual_id")
        prev = session.get("previous") or {}
        try:
            cur = self.current_defaults()
        except Exception as exc:
            return {"status": "failed", "message": f"Не удалось проверить устройства записи Windows: {exc}"}

        needs_restore = any(
            prev.get(str(role)) and cur.get(role) == vid for role in ROLE_IDS
        )
        if not needs_restore:
            self._clear_state()
            return {
                "status": "cleared",
                "message": (
                    "Найдена незавершённая сессия LoudPad, но микрофон Windows уже не указывает "
                    "на виртуальный кабель — устройства не изменялись."
                ),
            }

        ok, msg = self.restore()
        if ok:
            return {
                "status": "restored",
                "message": "Микрофон Windows восстановлен после предыдущего завершения LoudPad. " + msg,
            }
        return {"status": "partial", "message": "После предыдущего завершения LoudPad: " + msg}
