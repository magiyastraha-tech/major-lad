"""Канал управления: подключение, чат, файлы, состояние кабинета.

Звук и видео идут отдельно, по UDP (см. audio.py). Здесь — надёжный TCP:
рукопожатие, сообщения чата, передача файлов и очередь ожидания, когда
кабинет занят другим учеником.
"""
from __future__ import annotations

import json
import os
import re
import socket
import struct
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from . import config, history, media, runlog

APP_PORT = 45801
UDP_PORT = 45801
# Откуда узнать, как этот компьютер виден из интернета. Ученику нужен
# именно внешний адрес: домашний 192.168… за роутером не работает.
# Спрашиваем по очереди — один сервис может не отвечать из России.
IP_SERVICES = (
    "https://api.ipify.org",
    "https://ifconfig.me/ip",
    "https://icanhazip.com",
)
# Сколько ждём решения преподавателя, если место занято. Дольше держать
# ученика в неведении нечестно: он лучше узнает ответ и попробует позже.
WAIT_DECISION = 120
# Принятые по чату файлы тоже живут в Data: рядом с программой
# остаются только сам exe и папка Data.
SAVE_DIR = config.data_dir() / "received"


def _chat_id() -> str:
    """Уникальный номер сообщения.

    По нему сообщение находят обе стороны: удалили у себя — у собеседника
    исчезает то же самое, а не соседнее.
    """
    return uuid.uuid4().hex


def _metro_int(value, default: int, low: int, high: int) -> int:
    """Целое из сообщения собеседника, зажатое в разумные пределы.

    Значение приходит по сети, и испорченное число не должно ронять
    разговор: при непонятном берём умолчание.
    """
    try:
        out = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, out))


def _is_refused(exc: OSError) -> bool:
    """Кабинет закрыт: на том конце никто не слушает порт.

    У Windows это WinError 10061, у остальных — ECONNREFUSED."""
    return getattr(exc, "winerror", None) == 10061 or getattr(
        exc, "errno", None) in (111, 61)


def _is_timeout(exc: OSError) -> bool:
    """Сервер не ответил за отведённое время."""
    return isinstance(exc, TimeoutError) or getattr(
        exc, "winerror", None) == 10060 or getattr(exc, "errno", None) == 110


# ---------------------------------------------------------------------------
# Адрес компьютера: домашний и в интернете.
# ---------------------------------------------------------------------------

def local_ip() -> str:
    """Адрес этого компьютера в домашней сети (192.168… и подобные).

    Сокет никуда не подключается: он только спрашивает у системы, с
    какого адреса пошла бы посылка наружу. Так адрес находится и без
    интернета, сразу.
    """
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        return str(sock.getsockname()[0] or "")
    except OSError:
        return ""
    finally:
        if sock is not None:
            sock.close()


def _looks_like_ipv4(text: str) -> bool:
    """Ответ сервиса — адрес вида 95.165.1.2, а не страница с рекламой."""
    text = text.strip()
    if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", text):
        return False
    return all(0 <= int(part) <= 255 for part in text.split("."))


def public_ip(timeout: float = 6.0) -> str:
    """Адрес компьютера в интернете — тот, что диктуют ученику.

    Пустая строка — узнать не вышло: сервисы недоступны или сети нет.
    Это не ошибка программы, поэтому исключений наружу не пускаем.
    """
    for url in IP_SERVICES:
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": "MajorLad"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                text = response.read(64).decode("ascii", "ignore")
        except Exception:  # noqa: BLE001 — пробуем следующий сервис
            continue
        if _looks_like_ipv4(text):
            return text.strip()
    return ""


# ---------------------------------------------------------------------------
# Кадрирование сообщений: 4 байта длины + JSON в UTF-8.
# ---------------------------------------------------------------------------

def send_json(sock: socket.socket, obj: dict, lock: threading.Lock | None = None) -> None:
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    packet = struct.pack("!I", len(data)) + data
    if lock is not None:
        with lock:
            sock.sendall(packet)
    else:
        sock.sendall(packet)


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("соединение закрыто")
        buf.extend(chunk)
    return bytes(buf)


def recv_json(sock: socket.socket) -> dict:
    size = struct.unpack("!I", recv_exact(sock, 4))[0]
    return json.loads(recv_exact(sock, size).decode("utf-8"))


# ---------------------------------------------------------------------------
# Файлы
# ---------------------------------------------------------------------------

def _safe_name(name: str) -> str:
    name = os.path.basename((name or "файл").replace("\\", "/"))
    name = name.replace("\x00", "").strip()
    return name or "файл"


def save_received(name: str, data: bytes) -> str:
    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    path = SAVE_DIR / _safe_name(name)
    if path.exists():
        stem, suffix = path.stem, path.suffix
        i = 1
        while True:
            candidate = SAVE_DIR / f"{stem} ({i}){suffix}"
            if not candidate.exists():
                path = candidate
                break
            i += 1
    path.write_bytes(data)
    return str(path)


# ---------------------------------------------------------------------------
# Сервер (преподаватель)
# ---------------------------------------------------------------------------

def _tune_keepalive(sock: socket.socket) -> None:
    """Держит соединение живым и быстро узнаёт, что оно умерло.

    Без этого замолчавший собеседник висит часами: TCP не замечает, что
    на другом конце никого нет. Для кабинета это особенно дорого —
    мёртвый вход держит место занятым, и вернувшийся ученик получает
    «идёт урок».
    """
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        return
    # У Windows свои имена и своя форма вызова, у остальных — опции TCP.
    if os.name == "nt" and hasattr(socket, "SIO_KEEPALIVE_VALS"):
        try:
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 10000, 3000))
            return
        except OSError:
            pass
    for option, value in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5),
                          ("TCP_KEEPCNT", 3)):
        name = getattr(socket, option, None)
        if name is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, name, value)
        except OSError:
            pass


class Server:
    """Кабинет преподавателя. Один активный ученик, остальные ждут."""

    def __init__(self, name: str, on_status=None, on_chat=None, on_file=None,
                 on_peer=None, on_join_request=None, on_video_state=None,
                 on_metro_state=None, on_chat_delete=None, on_chat_edit=None,
                 on_history_loaded=None, on_media_list=None,
                 on_media_saved=None,
                 chat_history: list | None = None,
                 port: int = APP_PORT):
        self.name = name
        self.port = port
        # История переписки: тот же список, что показывает программа
        # преподавателя. Ученик забирает её постранично, когда листает вверх.
        self._chat_history = chat_history if chat_history is not None else []
        # Вызывается, когда в кабинет вошёл новый ученик и его переписка
        # подставлена: окно преподавателя перерисовывает чат.
        self.on_history_loaded = on_history_loaded or (lambda *a: None)
        self.on_status = on_status or (lambda *a: None)
        self.on_chat = on_chat or (lambda *a: None)
        self.on_chat_delete = on_chat_delete or (lambda *a: None)
        self.on_chat_edit = on_chat_edit or (lambda *a: None)
        self.on_file = on_file or (lambda *a: None)
        # Треки ученика: преподаватель просит список и получает выбранный
        # трек в ту же папку Media, что и свои.
        self.on_media_list = on_media_list or (lambda *a: None)
        self.on_media_saved = on_media_saved or (lambda *a: None)
        self.on_peer = on_peer or (lambda *a: None)
        self.on_video_state = on_video_state or (lambda *a: None)
        # Метроном включил или выключил ученик: щелчки заводит только одна
        # сторона, вторая свой метроном гасит.
        self.on_metro_state = on_metro_state or (lambda *a: None)
        # Второй ученик не входит молча и не висит в очереди: преподаватель
        # решает сам — заменить текущего или отказать.
        self.on_join_request = on_join_request or (lambda *a: None)
        self._sock: socket.socket | None = None
        self._active: "_Session | None" = None
        self._waiting: list["_Session"] = []
        self._lock = threading.Lock()
        self._running = False

    # -- жизненный цикл -----------------------------------------------------

    def start(self) -> bool:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", self.port))
            s.listen(5)
        except OSError as exc:
            self.on_status(f"Не удалось открыть кабинет на порту {self.port}: {exc}")
            return False
        self._sock = s
        self._running = True
        threading.Thread(target=self._accept_loop, daemon=True).start()
        self.on_status(f"Кабинет открыт. Порт {self.port}. Ожидание ученика.")
        return True

    def stop(self) -> None:
        self._running = False
        try:
            if self._sock:
                self._sock.close()
        except OSError:
            pass
        with self._lock:
            sessions = list(self._waiting)
            if self._active:
                sessions.append(self._active)
            # Кабинет закрыт: выходящие соединения уже не должны сообщать
            # «ученик отключился» — это перебило бы «Кабинет закрыт».
            self._active = None
            self._waiting.clear()
        # Сначала прощаемся, потом закрываем: иначе ученик видит только
        # оборванную связь и не понимает, что урок закончился.
        for session in sessions:
            session.end("closed")

    # -- очередь ------------------------------------------------------------

    def join(self, session: "_Session") -> bool:
        """Занять свободный кабинет. Если занят — False, без очереди."""
        with self._lock:
            if self._active is None:
                self._active = session
                return True
            return False

    def reclaim(self, session: "_Session") -> "_Session | None":
        """Отдаёт кабинет тому же ученику, вернувшемуся после обрыва.

        Мёртвое соединение может держать место ещё десятки секунд, пока
        TCP не решит, что оно оборвано. Ученику в это время кабинет
        кажется занятым, и он видит «идёт урок» на собственном месте.
        Возвращает отпущенный вход или None, если в кабинете другой.
        """
        with self._lock:
            active = self._active
            if active is None or active is session:
                return None
            if active.name_key != session.name_key:
                return None
            self._active = session
        return active

    @property
    def active_name(self) -> str:
        """Имя ученика, который сейчас в кабинете. Пусто — кабинет свободен."""
        with self._lock:
            return self._active.name if self._active is not None else ""

    def is_active(self, session: "_Session") -> bool:
        """Этот вход всё ещё занимает кабинет."""
        with self._lock:
            return self._active is session

    def activate_history(self, student: str) -> None:
        """Подставляет в кабинет переписку именно этого ученика.

        У программы преподавателя один список истории на всё время работы,
        и он же отдан серверу. Поэтому содержимое меняется на месте: новый
        список разошёлся бы с тем, что показывает окно. Меняем раньше, чем
        ученику уйдёт «готово», — иначе его первый запрос истории получил бы
        переписку предыдущего ученика.
        """
        loaded = history.load(student)
        with self._lock:
            self._chat_history[:] = loaded
        self.on_history_loaded(student)

    def request_join(self, session: "_Session") -> None:
        """Спросить преподавателя, пускать ли второго ученика."""
        with self._lock:
            if session not in self._waiting:
                self._waiting.append(session)
        self.on_join_request(session)

    def cancel_wait(self, session: "_Session") -> None:
        with self._lock:
            if session in self._waiting:
                self._waiting.remove(session)

    def decide(self, session: "_Session", accept: bool) -> None:
        """Ответ преподавателя на второй вход."""
        with self._lock:
            still_waiting = session in self._waiting
        if not still_waiting or session._closed:
            # Пока решали, ученик отключился или истекло время ожидания.
            # Принимать его некуда — и выгонять за него текущего нельзя.
            self.on_status(f"{session.name} уже не ждёт ответа.")
            return
        self.cancel_wait(session)
        if not accept:
            session.refuse()
            self.on_status(f"{session.name} не подключён: идёт урок.")
            return
        with self._lock:
            previous = self._active
            self._active = session
        # Текущего ученика отпускаем отдельно: его собственный выход из
        # чата уже не тронет кабинет, место занято новым.
        if previous is not None:
            previous.end("replaced")
            self.on_peer(False)
        session.promote()

    def leave(self, session: "_Session") -> None:
        ask = None
        with self._lock:
            if session is self._active:
                self._active = None
                self.on_peer(False)
                # Кабинет освободился. Если кто-то уже просится, спрашиваем
                # преподавателя заново — теперь про свободное место.
                if self._waiting:
                    ask = self._waiting[0]
            elif session in self._waiting:
                self._waiting.remove(session)
        if ask is not None:
            self.on_join_request(ask)

    def current(self) -> "_Session | None":
        with self._lock:
            return self._active

    # -- сообщения ----------------------------------------------------------

    def send_chat(self, text: str) -> str | None:
        """Возвращает номер сообщения или None, если отправить не вышло."""
        session = self.current()
        if session is None:
            self.on_status("В кабинете никого нет — сообщение не отправлено.")
            return None
        mid = _chat_id()
        ok = session.send_json({"type": "chat", "id": mid,
                                "from": self.name, "text": text})
        return mid if ok else None

    def send_chat_delete(self, mid: str) -> bool:
        session = self.current()
        if session is None:
            return False
        return session.send_json({"type": "chat_delete", "id": mid})

    def send_chat_edit(self, mid: str, text: str) -> bool:
        session = self.current()
        if session is None:
            return False
        return session.send_json({"type": "chat_edit", "id": mid, "text": text})

    def history_page(self, before: str = "", limit: int = 50) -> dict:
        """Порция истории для ученика: новые сообщения или более ранние."""
        chunk, more = history.page(list(self._chat_history), before, limit)
        return {
            "type": "chat_history",
            "messages": [
                {"id": str(m.get("id") or ""),
                 "time": str(m.get("time") or ""),
                 "from": str(m.get("sender") or ""),
                 "text": str(m.get("text") or "")}
                for m in chunk if m.get("id")
            ],
            "more": more,
        }

    def send_file(self, path: str) -> bool:
        session = self.current()
        if session is None:
            self.on_status("В кабинете никого нет — файл не отправлен.")
            return False
        return session.send_file(path)

    def request_logs(self) -> bool:
        """Просит ученика прислать свои журналы: работу и падения.

        Раньше журналы присылали вручную, и половина учеников этого
        не делала. Теперь преподаватель нажимает кнопку, ученик отправляет
        их сам, а сюда они ложатся в Data/Log с его именем в названии.
        """
        session = self.current()
        if session is None:
            self.on_status("В кабинете никого нет — журналы не запрошены.")
            return False
        ok = session.send_json({"type": "logs_req"})
        if ok:
            self.on_status("Запросил у ученика журналы — придут в папку Log.")
        else:
            self.on_status("Не удалось запросить журналы у ученика.")
        return ok

    def request_media_list(self) -> bool:
        """Просит ученика прислать список его треков."""
        session = self.current()
        if session is None:
            self.on_status("В кабинете никого нет — список треков не получен.")
            return False
        return session.send_json({"type": "media_list_req"})

    def request_media(self, name: str) -> bool:
        """Просит ученика прислать конкретный трек."""
        session = self.current()
        if session is None:
            self.on_status("В кабинете никого нет — трек не получен.")
            return False
        return session.send_json({"type": "media_get_req", "name": name})

    def send_video_state(self, on: bool) -> bool:
        """Сообщаем ученику, что камера включается или гаснет.

        Без этого у него замирает последний кадр, и он не понимает,
        что камеру просто выключили."""
        session = self.current()
        if session is None:
            return False
        return session.send_json({"type": "video", "on": bool(on)})

    def send_metro_state(self, on: bool, bpm: int = 90,
                         beats: int = 4, hello: bool = False) -> bool:
        """Сообщаем ученику, кто сейчас ведёт метроном.

        Щелчки рождаются только у того, кто включил метроном, и идут
        собеседнику в том же потоке, что и голос. Получив это сообщение,
        вторая сторона свой метроном выключает — иначе два щелчка идут
        вразнобой. hello — состояние сразу после входа в кабинет: тогда
        при обоюдном включении метроном остаётся за преподавателем.
        """
        session = self.current()
        if session is None:
            return False
        return session.send_json({"type": "metro", "on": bool(on),
                                  "bpm": int(bpm), "beats": int(beats),
                                  "hello": bool(hello)})

    def _accept_loop(self) -> None:
        while self._running:
            try:
                conn, addr = self._sock.accept()
            except OSError:
                return
            # Тот же обмен «жив ли ты», что и у ученика: иначе оборванное
            # соединение висит в кабинете, пока не истечёт само.
            _tune_keepalive(conn)
            session = _Session(self, conn, addr)
            threading.Thread(target=session.run, daemon=True).start()


class _Session:
    """Одно подключение ученика."""

    def __init__(self, server: Server, conn: socket.socket, addr):
        self.server = server
        self.conn = conn
        self.addr = addr
        self.name = "Ученик"
        self._send_lock = threading.Lock()
        self._promoted = threading.Event()
        self._refused = threading.Event()
        self._closed = False

    @property
    def name_key(self) -> str:
        """Имя для сверки «это тот же ученик»: без учёта регистра."""
        return " ".join(self.name.split()).casefold()

    def send_json(self, obj: dict) -> bool:
        try:
            send_json(self.conn, obj, self._send_lock)
            return True
        except OSError:
            self.close()
            return False

    def promote(self) -> None:
        self.server.activate_history(self.name)
        self._promoted.set()
        if self.send_json({"type": "ready"}):
            self.server.on_peer(True)
            self.server.on_status(f"Ученик в кабинете: {self.name}")

    def refuse(self) -> None:
        """Вежливо отказываем: место занято."""
        self._refused.set()
        self.send_json({"type": "rejected"})
        self.close()

    def end(self, reason: str) -> None:
        """Сообщаем, что урок закончен, и закрываем канал."""
        self.send_json({"type": "ended", "reason": reason})
        self.close()

    def run(self) -> None:
        try:
            hello = recv_json(self.conn)
        except Exception:
            self.close()
            return

        self.name = (str(hello.get("name") or "Ученик")).strip()[:40] or "Ученик"

        if self.server.join(self):
            self.server.activate_history(self.name)
            self.send_json({"type": "joined", "teacher": self.server.name})
            self.server.on_peer(True)
            self.server.on_status(f"Ученик в кабинете: {self.name}")
        elif (previous := self.server.reclaim(self)) is not None:
            # Тот же ученик вернулся после обрыва: его прежний вход висит
            # мёртвым и держит кабинет. Отпускаем его молча, без вопроса
            # преподавателю — ученик не должен видеть «идёт урок» на
            # своём же месте и ждать, пока истечёт TCP.
            self.server.on_status(
                f"Ученик {self.name} вернулся после обрыва связи.")
            previous.end("replaced")
            self.server.activate_history(self.name)
            self.send_json({"type": "joined", "teacher": self.server.name})
            self.server.on_peer(True)
        else:
            # Место занято: спрашиваем преподавателя, а не ставим молча
            # в очередь. Ученик в это время видит «ждёт решения».
            self.send_json({"type": "waiting"})
            self.server.request_join(self)
            self.server.on_status(f"{self.name} просит подключиться.")
            deadline = time.monotonic() + WAIT_DECISION
            while time.monotonic() < deadline:
                if self._promoted.is_set():
                    break
                if self._refused.is_set():
                    return
                time.sleep(0.1)
            else:
                self.server.cancel_wait(self)
                self.refuse()
                return
            if self._closed:
                return

        # Личная папка Media создаётся сама, как только ученик вошёл в
        # кабинет: преподавателю не надо заводить её руками, а трек,
        # добавленный «в папку ученика», сразу ляжет куда нужно.
        media.student_dir(self.name)

        self._chat_loop()

    def _chat_loop(self) -> None:
        while True:
            try:
                msg = recv_json(self.conn)
            except Exception:
                break
            # Кабинет уже занят другим учеником: этот вход больше ничего не
            # пишет в общую переписку и не читает её — у каждого ученика
            # теперь своя история.
            if not self.server.is_active(self):
                break
            kind = msg.get("type")
            if kind == "chat":
                self.server.on_chat(str(msg.get("from") or self.name),
                                    str(msg.get("text") or ""),
                                    str(msg.get("id") or _chat_id()))
            elif kind == "chat_delete":
                self.server.on_chat_delete(str(msg.get("id") or ""))
            elif kind == "chat_edit":
                self.server.on_chat_edit(str(msg.get("id") or ""),
                                         str(msg.get("text") or ""))
            elif kind == "chat_history_req":
                # Ученик открыл чат или долистал до верхнего сообщения —
                # отдаём ему очередную порцию прошлой переписки.
                self.send_json(self.server.history_page(
                    str(msg.get("before") or ""),
                    int(msg.get("limit") or 50)))
            elif kind == "file_start":
                size = int(msg.get("size") or 0)
                try:
                    data = recv_exact(self.conn, size)
                except Exception:
                    break
                if msg.get("log"):
                    # Ответ на кнопку «Запросить журналы»: кладём рядом
                    # со своим журналом, в Data/Log, с именем ученика —
                    # иначе журналы разных учеников не различить.
                    try:
                        path = runlog.save_received_log(
                            str(msg.get("name") or "журнал.log"), data,
                            self.name)
                    except OSError as exc:
                        self.server.on_status(f"Журнал не сохранён: {exc}")
                    else:
                        self.server.on_status(
                            f"Журнал ученика: Log/{path.name}.")
                        runlog.write(f"Журнал ученика сохранён: {path.name}")
                elif msg.get("media"):
                    # Ответ на запрос преподавателя: трек из папки Media
                    # ученика кладём в личную папку этого ученика, а не в
                    # общую Media: другим ученикам он виден не будет.
                    try:
                        path = media.import_track(str(msg.get("name") or ""),
                                                  data, folder=self.name)
                    except OSError as exc:
                        self.server.on_status(
                            f"Не удалось сохранить трек: {exc}")
                    else:
                        self.server.on_media_saved(str(path))
                else:
                    path = save_received(str(msg.get("name") or "файл"), data)
                    self.server.on_file(self.name, path)
                    # Подтверждение уходит ученику строкой в чат: он должен
                    # видеть, что файл дошёл.
                    self.send_json({
                        "type": "chat",
                        "id": _chat_id(),
                        "from": "система",
                        "text": "Файл получен преподавателем: "
                                f"{os.path.basename(path)}",
                    })
            elif kind == "media_list":
                if "tracks" in msg:
                    # Ответ ученика на просьбу преподавателя: список его
                    # треков. Окно преподавателя покажет их для выбора.
                    self.server.on_media_list(list(msg.get("tracks") or []))
                else:
                    # Ученик просит список треков из папки Media
                    # преподавателя. Отдаём только его личную папку:
                    # ни корень Media, ни чужие папки он не видит.
                    tracks = []
                    for p in media.tracks_for(self.name):
                        try:
                            tracks.append({"name": p.name,
                                           "size": p.stat().st_size})
                        except OSError:
                            continue
                    self.send_json({"type": "media_list", "tracks": tracks})
            elif kind == "media_get":
                # Ученик выбрал трек — отдаём его файлом, чтобы он лёг
                # в его собственную папку Media.
                name = str(msg.get("name") or "")
                path = next((p for p in media.tracks_for(self.name)
                             if p.name == name), None)
                if path is None:
                    self.send_json({"type": "media_error",
                                    "text": "Трек не найден."})
                else:
                    self.send_media(path)
            elif kind == "video":
                self.server.on_video_state(bool(msg.get("on")))
            elif kind == "metro":
                self.server.on_metro_state(
                    bool(msg.get("on")),
                    _metro_int(msg.get("bpm"), 90, 20, 400),
                    _metro_int(msg.get("beats"), 4, 1, 16),
                    bool(msg.get("hello")))
        self.server.leave(self)
        self.close()

    def send_file(self, path: str) -> bool:
        p = Path(path)
        try:
            data = p.read_bytes()
        except OSError:
            self.server.on_status("Не удалось прочитать файл.")
            return False
        try:
            send_json(self.conn, {"type": "file_start", "name": p.name,
                                  "size": len(data)}, self._send_lock)
            with self._send_lock:
                self.conn.sendall(data)
            return True
        except OSError:
            self.close()
            return False

    def send_media(self, path: str) -> bool:
        """Отправляет трек из папки Media. Пометка media говорит клиенту,
        что файл нужно положить в Media, а не в папку принятых файлов."""
        p = Path(path)
        try:
            data = p.read_bytes()
        except OSError:
            self.send_json({"type": "media_error",
                            "text": "Не удалось прочитать трек."})
            return False
        try:
            send_json(self.conn, {"type": "file_start", "name": p.name,
                                  "size": len(data), "media": True},
                      self._send_lock)
            with self._send_lock:
                self.conn.sendall(data)
            return True
        except OSError:
            self.close()
            return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.conn.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Клиент (ученик)
# ---------------------------------------------------------------------------

class Client:
    """Клиент ученика: подключается по сохранённому адресу и ждёт кабинет."""

    def __init__(self, name: str, host: str, port: int = APP_PORT,
                 on_status=None, on_chat=None, on_file=None,
                 on_ready=None, on_busy=None, on_peer=None,
                 on_ended=None, on_media_list=None, on_media_saved=None,
                 on_video_state=None, on_metro_state=None,
                 on_chat_delete=None, on_chat_edit=None,
                 on_history=None):
        self.name = name
        self.host = host
        self.port = port
        self.on_status = on_status or (lambda *a: None)
        self.on_chat = on_chat or (lambda *a: None)
        self.on_chat_delete = on_chat_delete or (lambda *a: None)
        self.on_chat_edit = on_chat_edit or (lambda *a: None)
        # Порция прошлой переписки от преподавателя: сообщения и признак
        # «раньше есть ещё».
        self.on_history = on_history or (lambda *a: None)
        self.on_file = on_file or (lambda *a: None)
        self.on_ready = on_ready or (lambda *a: None)
        self.on_busy = on_busy or (lambda *a: None)
        self.on_peer = on_peer or (lambda *a: None)
        # Код окончания: closed — кабинет закрыли, replaced — подключили
        # другого ученика, rejected — не пустили, lost — связь оборвалась.
        self.on_ended = on_ended or (lambda *a: None)
        # Список треков преподавателя и трек, сохранённый в свою папку Media.
        self.on_media_list = on_media_list or (lambda *a: None)
        self.on_media_saved = on_media_saved or (lambda *a: None)
        # Камера собеседника включилась или погасла.
        self.on_video_state = on_video_state or (lambda *a: None)
        # Метроном включил или выключил преподаватель: свой гасим, его
        # щелчки слышим в общем потоке.
        self.on_metro_state = on_metro_state or (lambda *a: None)
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._connected = False
        # Выход по кнопке «Отключиться»: это не окончание урока, и объявлять
        # о нём как о разрыве связи не нужно.
        self._user_closed = False

    def connect(self) -> bool:
        self.disconnect()
        # Новое подключение — новое отношение к разрыву: прошлое «Отключиться»
        # больше не действует.
        self._user_closed = False
        try:
            sock = socket.create_connection((self.host, self.port), timeout=6)
        except OSError as exc:
            self.on_peer(False)
            # Кабинет закрыт — это не поломка, а обычная ситуация: ученик
            # запустил программу раньше преподавателя. Технический текст
            # ошибки человеку ничего не говорит.
            if _is_refused(exc):
                self.on_status("Кабинет пока закрыт. Подождите преподавателя.")
                self.on_ended("refused")
            elif _is_timeout(exc):
                self.on_status("Преподаватель не отвечает. Проверьте, "
                               "открыт ли кабинет и совпадает ли адрес.")
                self.on_ended("timeout")
            else:
                self.on_status(f"Не удалось подключиться к {self.host}: {exc}")
                # Сети нет вовсе (не «кабинет закрыт» и не «не отвечает»):
                # интерфейс перейдёт в ожидание и попробует ещё раз.
                self.on_ended("network")
            return False

        self._sock = sock
        # Тайм-аут шесть секунд нужен только на подключение и обмен
        # приветствием. Дальше канал живёт в обычном блокирующем режиме:
        # с оставшимся тайм-аутом чтение обрывалось через шесть секунд тишины
        # в чате, хотя соединение было целым — ученика выкидывало из кабинета.
        try:
            send_json(sock, {"type": "hello", "name": self.name}, self._send_lock)
            answer = recv_json(sock)
        except Exception as exc:
            self.on_status(f"Сервер не ответил: {exc}")
            self.disconnect(sock)
            return False
        self._keepalive(sock)
        sock.settimeout(None)

        if answer.get("type") in ("busy", "waiting"):
            self.on_busy()
            threading.Thread(target=self._wait_ready, daemon=True).start()
        else:
            self._connected = True
            self.on_peer(True)
            self.on_ready(str(answer.get("teacher") or "Преподаватель"))
            threading.Thread(target=self._read_loop, daemon=True).start()
        return True

    @staticmethod
    def _keepalive(sock: socket.socket) -> None:
        _tune_keepalive(sock)

    def _wait_ready(self) -> None:
        sock = self._sock
        reason = "lost"
        try:
            while True:
                answer = recv_json(sock)
                kind = answer.get("type")
                if kind == "ready":
                    break
                if kind == "rejected":
                    reason = "rejected"
                    break
                if kind == "ended":
                    reason = "closed"
                    break
            else:  # pragma: no cover - цикл выходит только через break
                pass
        except Exception:
            pass
        else:
            if reason == "lost":
                self._connected = True
                self.on_peer(True)
                self.on_ready("Преподаватель")
                self._read_loop(sock)
                return
        user = self._user_closed
        self.disconnect(sock)
        # Пока ждали ответа, могли подключиться заново: тогда это старое
        # соединение, и трогать состояние нового нельзя.
        if self._sock is None:
            self.on_peer(False)
            if not user:
                self.on_ended(reason)

    def _read_loop(self, sock: socket.socket | None = None) -> None:
        sock = sock or self._sock
        reason = "lost"
        try:
            while True:
                msg = recv_json(sock)
                kind = msg.get("type")
                if kind == "chat":
                    sender = str(msg.get("from") or "Преподаватель")
                    text = str(msg.get("text") or "")
                    self.on_chat(sender, text, str(msg.get("id") or _chat_id()))
                elif kind == "chat_delete":
                    self.on_chat_delete(str(msg.get("id") or ""))
                elif kind == "chat_edit":
                    self.on_chat_edit(str(msg.get("id") or ""),
                                      str(msg.get("text") or ""))
                elif kind == "chat_history":
                    msgs = [m for m in (msg.get("messages") or [])
                            if isinstance(m, dict) and m.get("id")]
                    self.on_history(msgs, bool(msg.get("more")))
                elif kind == "file_start":
                    size = int(msg.get("size") or 0)
                    data = recv_exact(sock, size)
                    if msg.get("media"):
                        # Трек из папки Media преподавателя: кладём его
                        # в свою Media, чтобы можно было сразу включить.
                        try:
                            path = media.import_track(
                                str(msg.get("name") or "трек"), data)
                        except OSError as exc:
                            self.on_status(f"Не удалось сохранить трек: {exc}")
                            continue
                        self.on_media_saved(str(path))
                    else:
                        path = save_received(str(msg.get("name") or "файл"),
                                             data)
                        self.on_file("Преподаватель", path)
                elif kind == "media_list":
                    tracks = [str(t.get("name") or "")
                              for t in (msg.get("tracks") or [])
                              if t.get("name")]
                    self.on_media_list(tracks)
                elif kind == "media_list_req":
                    # Преподаватель просит список треков из нашей Media.
                    tracks = []
                    for p in media.list_tracks():
                        try:
                            tracks.append({"name": p.name,
                                           "size": p.stat().st_size})
                        except OSError:
                            continue
                    send_json(sock, {"type": "media_list", "tracks": tracks},
                              self._send_lock)
                elif kind == "media_get_req":
                    # Преподаватель выбрал трек — отдаём его файлом.
                    name = str(msg.get("name") or "")
                    path = next((p for p in media.list_tracks()
                                 if p.name == name), None)
                    if path is None:
                        self.on_status("Трек не найден в папке Media.")
                    else:
                        self.send_media(str(path))
                elif kind == "logs_req":
                    # Преподаватель нажал «Запросить журналы»: отправляем
                    # свои сами, без возни с файлами и пересылкой вручную.
                    self._send_logs(sock)
                elif kind == "media_error":
                    self.on_status(str(msg.get("text") or "Трек не получен."))
                elif kind == "video":
                    self.on_video_state(bool(msg.get("on")))
                elif kind == "metro":
                    self.on_metro_state(
                        bool(msg.get("on")),
                        _metro_int(msg.get("bpm"), 90, 20, 400),
                        _metro_int(msg.get("beats"), 4, 1, 16),
                        bool(msg.get("hello")))
                elif kind == "ended":
                    reason = str(msg.get("reason") or "closed")
                    break
        except Exception:
            pass
        finally:
            user = self._user_closed
            self.disconnect(sock)
            # Старый поток чтения не должен объявлять о разрыве поверх
            # нового подключения.
            if self._sock is None:
                self.on_peer(False)
                # Код окончания идёт последним: обработчик ставит финальный
                # статус, и местный звук не перебивает его своим сообщением.
                if not user:
                    self.on_ended(reason)

    def send_chat(self, text: str) -> str | None:
        """Возвращает номер сообщения или None, если отправить не вышло."""
        sock = self._sock
        if sock is None or not self._connected:
            self.on_status("Нет соединения — сообщение не отправлено.")
            return None
        mid = _chat_id()
        try:
            send_json(sock, {"type": "chat", "id": mid,
                             "from": self.name, "text": text},
                      self._send_lock)
            return mid
        except OSError:
            self.disconnect()
            return None

    def send_chat_delete(self, mid: str) -> bool:
        sock = self._sock
        if sock is None or not self._connected:
            return False
        try:
            send_json(sock, {"type": "chat_delete", "id": mid}, self._send_lock)
            return True
        except OSError:
            self.disconnect()
            return False

    def send_chat_edit(self, mid: str, text: str) -> bool:
        sock = self._sock
        if sock is None or not self._connected:
            return False
        try:
            send_json(sock, {"type": "chat_edit", "id": mid, "text": text},
                      self._send_lock)
            return True
        except OSError:
            self.disconnect()
            return False

    def request_history(self, before: str = "", limit: int = 50) -> bool:
        """Попросить у преподавателя прошлую переписку.

        Пустой before — самые новые сообщения; иначе — те, что были
        до указанного, чтобы листать вверх по одной порции."""
        sock = self._sock
        if sock is None or not self._connected:
            return False
        try:
            send_json(sock, {"type": "chat_history_req", "before": before,
                             "limit": limit}, self._send_lock)
            return True
        except OSError:
            self.disconnect()
            return False

    def _send_logs(self, sock) -> None:
        """Отправляет преподавателю журналы работы и падений.

        Вызывается на его запрос — кнопкой «Запросить журналы». Что
        отправлено, говорится вслух строкой состояния: ученику не нужно
        ничего искать и пересылать вручную.
        """
        sent = []
        for path in (runlog.log_path(), runlog.crash_path()):
            try:
                data = path.read_bytes()
            except OSError:
                continue
            try:
                send_json(sock, {"type": "file_start", "name": path.name,
                                 "size": len(data), "log": True},
                          self._send_lock)
                with self._send_lock:
                    sock.sendall(data)
            except OSError:
                self.on_status("Связь оборвалась, журналы не отправлены.")
                return
            sent.append(path.name)
        if sent:
            self.on_status("Журналы отправлены преподавателю: "
                           + ", ".join(sent) + ".")
        else:
            self.on_status("Своих журналов не нашлось — отправлять нечего.")

    def send_file(self, path: str) -> bool:
        sock = self._sock
        if sock is None or not self._connected:
            self.on_status("Нет соединения — файл не отправлен.")
            return False
        p = Path(path)
        try:
            data = p.read_bytes()
            send_json(sock, {"type": "file_start", "name": p.name,
                             "size": len(data)}, self._send_lock)
            with self._send_lock:
                sock.sendall(data)
            return True
        except OSError:
            self.disconnect()
            return False

    def send_media(self, path: str) -> bool:
        """Отправляет трек преподавателю по его просьбе.

        Файл помечен media: у преподавателя он ляжет в папку Media,
        а не в принятые файлы.
        """
        sock = self._sock
        if sock is None or not self._connected:
            return False
        p = Path(path)
        try:
            data = p.read_bytes()
            send_json(sock, {"type": "file_start", "name": p.name,
                             "size": len(data), "media": True},
                      self._send_lock)
            with self._send_lock:
                sock.sendall(data)
            return True
        except OSError:
            self.disconnect()
            return False

    def request_media_list(self) -> bool:
        """Спросить у преподавателя, какие треки есть в его папке Media."""
        sock = self._sock
        if sock is None or not self._connected:
            self.on_status("Нет соединения — список треков не получен.")
            return False
        try:
            send_json(sock, {"type": "media_list"}, self._send_lock)
            return True
        except OSError:
            self.disconnect()
            return False

    def request_media(self, name: str) -> bool:
        """Попросить преподавателя прислать трек в свою папку Media."""
        sock = self._sock
        if sock is None or not self._connected:
            self.on_status("Нет соединения — трек не получен.")
            return False
        try:
            send_json(sock, {"type": "media_get", "name": name},
                      self._send_lock)
            return True
        except OSError:
            self.disconnect()
            return False

    def send_video_state(self, on: bool) -> bool:
        """Сообщить преподавателю, что камера включается или гаснет."""
        sock = self._sock
        if sock is None or not self._connected:
            return False
        try:
            send_json(sock, {"type": "video", "on": bool(on)}, self._send_lock)
            return True
        except OSError:
            self.disconnect()
            return False

    def send_metro_state(self, on: bool, bpm: int = 90,
                         beats: int = 4, hello: bool = False) -> bool:
        """Сообщить преподавателю, что метроном включён или выключен.

        Метроном заводит только одна сторона: включил у себя — щелчки
        уходят собеседнику потоком, и его собственный метроном молчит.
        hello — состояние сразу после подключения, а не нажатие кнопки.
        """
        sock = self._sock
        if sock is None or not self._connected:
            return False
        try:
            send_json(sock, {"type": "metro", "on": bool(on),
                             "bpm": int(bpm), "beats": int(beats),
                             "hello": bool(hello)},
                      self._send_lock)
            return True
        except OSError:
            self.disconnect()
            return False

    def stop(self) -> None:
        """Отключение по кнопке. Звонок об окончании урока не приходит."""
        self._user_closed = True
        self.disconnect()

    def disconnect(self, sock: socket.socket | None = None) -> None:
        """Закрывает соединение.

        sock — то соединение, которое завершилось само (поток чтения или
        ожидания). Если к этому моменту уже подключились заново, новый сокет
        трогать нельзя: иначе свежее подключение закрывалось старым потоком
        и программа падала с WinError 10038 «операция на не-сокете».
        """
        current = self._sock
        if sock is None:
            sock = current
        if current is not None and sock is current:
            self._sock = None
            self._connected = False
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
