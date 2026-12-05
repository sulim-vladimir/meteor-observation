# -*- coding: utf-8 -*-
"""
Налаштування Luckfox Pico (Plus/Pro/Max) з камерою SC3336 як метеорної камери.

Запускається на комп'ютері (Windows 7+ / Linux), підключається до плати по SSH,
правит конфіг rkipc і перезапускає відеосервіс. Python 3.8+.

Що змінюється:
  * ручна витримка 1/25 с при 25 кадр/с (підсилення лишається автоматичним через
    помилку в rkipc, тому --gain фактично не діє);
  * нічний режим (чорно-білий, IR-фільтр прибраний, якщо він є);
  * різкість і шумозаглушення - заводські 50% (можна змінити: --sharpness,
    --spatial-nr, --temporal-nr; без шумодаву кодек губить деталі в шумі);
  * вимкнений напис дати/часу на кадрі (заважає детектору);
  * H.264, 1280x720, 6 Мбіт/с (легко для старого ПК, менше шуму на піксель);
  * за бажанням: запис відео на microSD самою платою (--record-sd).

Чому правиться заводський файл: при кожному завантаженні плата копіює
/oem/usr/share/rkipc-*.ini поверх /userdata/rkipc.ini. Тому скрипт робить
резервну копію заводського файлу (<файл>.orig) і змінює саме його.
Повернути все як було:  python luckfox_meteor_setup.py --restore

Встановлення залежностей на Windows 7 (Python 3.8):
  pip install paramiko==2.12.0 cryptography==3.3.2 bcrypt==3.2.2 pynacl==1.5.0
"""

from __future__ import print_function

import argparse
import datetime
import difflib
import os
import re
import sys
import time

try:
    import paramiko
except ImportError:
    print("Не знайдено бібліотеку paramiko. Встановіть її командою:\n"
          "  pip install paramiko==2.12.0 cryptography==3.3.2 bcrypt==3.2.2 pynacl==1.5.0")
    sys.exit(1)


USERDATA_INI = "/userdata/rkipc.ini"
FACTORY_LINK = "/tmp/rkipc-factory-config.ini"
FALLBACK_FACTORY = "/oem/usr/share/rkipc-300w.ini"   # SC3336


# --------------------------------------------------------------------------
# Робота з ini без втрати коментарів і порядку рядків
# --------------------------------------------------------------------------

_KEY_RE = re.compile(r"^(\s*)([^=;\[\s][^=]*?)\s*=\s*(.*)$")


def ini_set(lines, section, key, value):
    """Встановлює key = value у секції [section]. Повертає старе значення або None."""
    header = "[%s]" % section
    start = None
    for i, line in enumerate(lines):
        if line.strip() == header:
            start = i
            break

    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(header)
        lines.append("%s = %s" % (key, value))
        return None

    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].strip().startswith("["):
            end = j
            break

    for j in range(start + 1, end):
        m = _KEY_RE.match(lines[j])
        if not m or m.group(2).strip() != key:
            continue
        rest = m.group(3)
        cm = re.match(r"^(.*?)(\s*;.*)?$", rest)
        old = cm.group(1).strip()
        comment = cm.group(2) or ""
        lines[j] = "%s%s = %s%s" % (m.group(1), key, value, comment)
        return old

    # ключа немає - додаємо після останнього непорожнього рядка секції
    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, "%s = %s" % (key, value))
    return None


def meteor_settings(args):
    """Список змін: (секція, ключ, значення)."""
    s = []
    for isp in ("isp.0", "isp.1"):           # isp.1 - запасний "нічний" сценарій
        s += [
            (isp + ".adjustment", "fps", str(args.fps)),
            (isp + ".exposure", "exposure_mode", "manual"),
            (isp + ".exposure", "gain_mode", "manual"),
            (isp + ".exposure", "exposure_time", args.exposure),
            (isp + ".exposure", "exposure_gain", str(args.gain)),
            (isp + ".night_to_day", "night_to_day", "night"),
            (isp + ".night_to_day", "ircut_filter_action", "night"),
            (isp + ".night_to_day", "over_exposure_suppress", "close"),
            (isp + ".blc", "hdr", "close"),
            (isp + ".blc", "wdr", "close"),
            (isp + ".blc", "hlc", "close"),
            (isp + ".adjustment", "sharpness", str(args.sharpness)),
            # rkipc застосовує обидва рівні лише в режимі mixnr; у режимі "close"
            # він НЕ вимикає фільтри, а ставить заводські 50%
            (isp + ".enhancement", "noise_reduce_mode", "mixnr"),
            (isp + ".enhancement", "spatial_denoise_level", str(args.spatial_nr)),
            (isp + ".enhancement", "temporal_denoise_level", str(args.temporal_nr)),
            (isp + ".enhancement", "dehaze", "close"),
            (isp + ".video_adjustment", "scene_mode", "outdoor"),
        ]
    s += [
        ("isp", "scenario", "normal"),
        ("isp", "init_form_ini", "1"),
        # напис дати/часу на кадрі заважає детектору
        ("osd.common", "enable_osd", "0"),
        ("osd.1", "enabled", "0"),
        # основний потік
        ("video.0", "src_frame_rate_num", str(args.fps)),
        ("video.0", "src_frame_rate_den", "1"),
        ("video.0", "dst_frame_rate_num", str(args.fps)),
        ("video.0", "dst_frame_rate_den", "1"),
        ("video.0", "output_data_type", "H.264"),
        ("video.0", "width", args.resolution.split("x")[0]),
        ("video.0", "height", args.resolution.split("x")[1]),
        ("video.0", "max_rate", str(args.bitrate)),
        ("video.0", "mid_rate", str(args.bitrate // 2)),
        ("video.0", "gop", str(args.fps * 2)),
    ]
    if args.record_sd:
        s += [
            ("storage", "mount_path", "/mnt/sdcard"),
            ("storage.0", "enable", "1"),
            ("storage.0", "file_format", "mp4"),
            ("storage.0", "file_duration", "300"),
        ]
    return s


# --------------------------------------------------------------------------
# SSH
# --------------------------------------------------------------------------

class Board(object):
    def __init__(self, host, user, password, port=22):
        self.host = host
        self.ssh = paramiko.SSHClient()
        # плата у вашій локальній мережі; ключ хоста приймаємо автоматично
        self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.ssh.connect(host, port=port, username=user, password=password,
                         timeout=10, look_for_keys=False, allow_agent=False)

    def run(self, cmd, stdin_data=None, timeout=60):
        chan = self.ssh.get_transport().open_session()
        chan.settimeout(timeout)
        chan.exec_command(cmd)
        if stdin_data is not None:
            data = stdin_data.encode("utf-8") if isinstance(stdin_data, str) else stdin_data
            view = memoryview(data)
            while view:
                n = chan.send(view[:32768])
                view = view[n:]
            chan.shutdown_write()
        out, err = b"", b""
        while True:
            if chan.recv_ready():
                out += chan.recv(65536)
            if chan.recv_stderr_ready():
                err += chan.recv_stderr(65536)
            if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                break
            time.sleep(0.02)
        rc = chan.recv_exit_status()
        chan.close()
        return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def read(self, path):
        rc, out, err = self.run("cat '%s'" % path)
        if rc != 0:
            raise IOError("Не вдалося прочитати %s: %s" % (path, err.strip()))
        return out

    def exists(self, path):
        return self.run("[ -e '%s' ]" % path)[0] == 0

    def write(self, path, text):
        tmp = path + ".meteor_tmp"
        rc, _, err = self.run("cat > '%s'" % tmp, stdin_data=text)
        if rc != 0:
            raise IOError("Не вдалося записати %s: %s" % (tmp, err.strip()))
        rc, _, err = self.run("mv -f '%s' '%s' && sync" % (tmp, path))
        if rc != 0:
            raise IOError("Не вдалося замінити %s: %s" % (path, err.strip()))

    def make_writable(self, path):
        """Перевіряє, чи можна писати в каталог файлу; за потреби перемонтовує rw."""
        d = os.path.dirname(path) or "/"
        probe = "touch '%s/.meteor_w' 2>/dev/null && rm -f '%s/.meteor_w'" % (d, d)
        if self.run(probe)[0] == 0:
            return True
        self.run("mount -o remount,rw /oem 2>/dev/null; mount -o remount,rw / 2>/dev/null")
        return self.run(probe)[0] == 0

    # SSH-команда не читає /etc/profile, тому rkipc і його бібліотеки можуть не знаходитись
    ENV = ("[ -f /etc/profile ] && . /etc/profile >/dev/null 2>&1; "
           "export PATH=\"$PATH:/oem/usr/bin:/oem/bin:/usr/bin:/usr/sbin:/bin:/sbin\"; "
           "export LD_LIBRARY_PATH=\"$LD_LIBRARY_PATH:/oem/usr/lib:/oem/lib:/usr/lib:/lib\"; ")

    def is_running(self):
        return self.run(self.ENV + "pidof rkipc >/dev/null 2>&1")[0] == 0

    def stop_rkipc(self):
        """Зупиняє rkipc. Важливо: при виході rkipc зберігає СВОЇ налаштування в
        /userdata/rkipc.ini, тому конфіг треба писати тільки після зупинки."""
        self.run(self.ENV + r"""
killall rkipc 2>/dev/null
i=0
while pidof rkipc >/dev/null 2>&1 && [ $i -lt 20 ]; do sleep 1; i=$((i+1)); done
pidof rkipc >/dev/null 2>&1 && killall -9 rkipc 2>/dev/null
sleep 1
exit 0
""", timeout=60)
        return not self.is_running()

    def start_rkipc(self):
        script = self.ENV + r"""
BIN=$(command -v rkipc)
[ -z "$BIN" ] && [ -x /oem/usr/bin/rkipc ] && BIN=/oem/usr/bin/rkipc
if [ -z "$BIN" ]; then echo "rkipc not found" >/tmp/rkipc-meteor.log; exit 1; fi
A=""
[ -d /oem/usr/share/iqfiles ] && A="-a /oem/usr/share/iqfiles"
if command -v setsid >/dev/null 2>&1; then S=setsid; else S=nohup; fi
cd /
echo "start: $BIN $A" >/tmp/rkipc-meteor.log
$S $BIN $A </dev/null >>/tmp/rkipc-meteor.log 2>&1 &
exit 0
"""
        self.run(script, timeout=60)
        for _ in range(25):
            time.sleep(1)
            if self.is_running():
                time.sleep(3)                       # переконатися, що не впав одразу
                if self.is_running():
                    return True
        return False

    def restart_rkipc(self):
        self.stop_rkipc()
        return self.start_rkipc()

    def status(self):
        rc, out, _ = self.run(self.ENV + "echo uptime: $(cat /proc/uptime | cut -d' ' -f1) s; "
                              "echo factory: $(readlink -f /tmp/rkipc-factory-config.ini); "
                              "echo --- /userdata/rkipc.ini:; grep -E "
                              "'^(output_data_type|exposure_mode|exposure_time|night_to_day|max_rate) ' "
                              "/userdata/rkipc.ini; "
                              "echo --- rkipc:; pidof rkipc; command -v rkipc; "
                              "ls -l /oem/usr/bin/rkipc 2>&1; echo ---; "
                              "tail -n 40 /tmp/rkipc-meteor.log 2>&1; echo ---; "
                              "free 2>/dev/null | head -3; dmesg | tail -n 15")
        return out

    def close(self):
        self.ssh.close()


# --------------------------------------------------------------------------

def find_factory_ini(board, forced=None):
    if forced:
        return forced
    rc, out, _ = board.run("readlink -f %s 2>/dev/null" % FACTORY_LINK)
    path = out.strip()
    if rc == 0 and path and path != FACTORY_LINK and board.exists(path):
        return path
    if board.exists(FALLBACK_FACTORY):
        return FALLBACK_FACTORY
    return None


def save_local_backup(host, name, text):
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "luckfox_backups")
    if not os.path.isdir(folder):
        os.makedirs(folder)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(folder, "%s_%s_%s" % (host.replace(":", "_"), stamp, name))
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return path


def ask_yes(question):
    try:
        ans = input(question + " [y/N]: ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes", "т", "так", "д", "да")


def print_status(board):
    print("\n===== стан плати (rkipc / журнал / пам'ять / dmesg) =====")
    print(board.status())
    print("=" * 60)


def do_restore(board, factory, reboot=False):
    orig = factory + ".orig"
    if not board.exists(orig):
        print("Резервної копії %s на платі немає - відновлювати нічого." % orig)
        return 1
    if not board.make_writable(factory):
        print("Каталог %s доступний лише для читання." % os.path.dirname(factory))
        return 1
    if not reboot:
        board.stop_rkipc()
    rc, _, err = board.run("cp -f '%s' '%s' && cp -f '%s' '%s' && sync"
                           % (orig, factory, orig, USERDATA_INI))
    if rc != 0:
        print("Помилка відновлення: " + err.strip())
        return 1
    print("Заводські налаштування повернуто.")
    if reboot:
        reboot_board(board)
        return 0
    print("Запускаю rkipc...")
    if board.start_rkipc():
        print("rkipc працює.")
        return 0
    print_status(board)
    print("rkipc не запустився. Спробуйте: python luckfox_meteor_setup.py --restore --reboot")
    return 1


def reboot_board(board):
    print("Перезавантажую плату...")
    try:
        board.run("sync; reboot", timeout=10)
    except Exception:  # noqa - з'єднання обривається під час перезавантаження
        pass
    print("Зачекайте ~40 секунд, потім перевірте: python meteor_detect.py --preview")


def main():
    p = argparse.ArgumentParser(description="Налаштування Luckfox Pico як метеорної камери")
    p.add_argument("--host", default="192.168.0.106")
    p.add_argument("--user", default="root")
    p.add_argument("--password", default="luckfox")
    p.add_argument("--port", type=int, default=22)
    p.add_argument("--fps", type=int, default=25, help="кадрів/с (типово 25)")
    p.add_argument("--exposure", default="1/25",
                   help="витримка, напр. 1/25 (не довша за 1/fps)")
    p.add_argument("--gain", type=int, default=32,
                   help="підсилення 1..100. УВАГА: через помилку в rkipc ручне підсилення не діє, "
                        "лишається автоматичним")
    p.add_argument("--bitrate", type=int, default=6144,
                   help="макс. бітрейт основного потоку, кбіт/с (типово 6144 - максимум rkipc)")
    p.add_argument("--resolution", default="1280x720",
                   choices=["2304x1296", "1920x1080", "1280x720"],
                   help="роздільність основного потоку (типово 1280x720: легше для ПК, "
                        "менше шуму на піксель)")
    p.add_argument("--sharpness", type=int, default=50,
                   help="програмна різкість 0..100 (типово 50 = заводська; 0 = вимкнена)")
    p.add_argument("--spatial-nr", type=int, default=50,
                   help="просторове шумозаглушення 0..100 (50 = заводське). Більше - менше "
                        "зерна, але трохи розмиває")
    p.add_argument("--temporal-nr", type=int, default=50,
                   help="часове шумозаглушення 0..100 (50 = заводське). Більше - менше шуму, "
                        "але слабкі швидкі метеори тьмянішають")
    p.add_argument("--record-sd", action="store_true",
                   help="плата сама пише відео на microSD (/mnt/sdcard), файли по 5 хв")
    p.add_argument("--factory-ini", help="вручну вказати заводський ini на платі")
    p.add_argument("--restore", action="store_true", help="повернути заводські налаштування")
    p.add_argument("--status", action="store_true", help="показати стан rkipc і журнал")
    p.add_argument("--dry-run", action="store_true", help="лише показати зміни")
    p.add_argument("--reboot", action="store_true",
                   help="перезавантажити плату замість перезапуску rkipc")
    p.add_argument("-y", "--yes", action="store_true", help="не питати підтвердження")
    args = p.parse_args()

    if args.fps < 1 or args.fps > 30:
        p.error("--fps має бути від 1 до 30")
    if not 1 <= args.gain <= 100:
        p.error("--gain має бути від 1 до 100")
    for name in ("sharpness", "spatial_nr", "temporal_nr"):
        if not 0 <= getattr(args, name) <= 100:
            p.error("--%s має бути від 0 до 100" % name.replace("_", "-"))

    print("Підключаюся до %s@%s ..." % (args.user, args.host))
    try:
        board = Board(args.host, args.user, args.password, args.port)
    except Exception as e:  # noqa
        print("Не вдалося підключитися: %s" % e)
        print("Перевірте IP (ping %s), логін/пароль і що плата в мережі." % args.host)
        return 1

    try:
        if not board.exists(USERDATA_INI):
            print("На платі немає %s - камера не розпізнана або rkipc не запускався.\n"
                  "Перевірте шлейф камери (металеві контакти - як у інструкції Luckfox) "
                  "і перезавантажте плату." % USERDATA_INI)
            return 1

        factory = find_factory_ini(board, args.factory_ini)
        if not factory:
            print("Не знайшов заводський ini. Вкажіть його: --factory-ini /oem/usr/share/rkipc-XXX.ini")
            return 1
        print("Заводський конфіг: " + factory)

        if args.status:
            print_status(board)
            return 0

        if args.restore:
            return do_restore(board, factory, args.reboot)

        orig = factory + ".orig"
        # беремо за основу оригінал, якщо скрипт уже запускали
        base_path = orig if board.exists(orig) else factory
        original = board.read(base_path)
        lines = original.replace("\r\n", "\n").split("\n")
        trailing_nl = original.endswith("\n")
        if trailing_nl and lines and lines[-1] == "":
            lines.pop()

        for section, key, value in meteor_settings(args):
            ini_set(lines, section, key, value)
        new_text = "\n".join(lines) + ("\n" if trailing_nl else "")

        current = board.read(factory)
        diff = list(difflib.unified_diff(current.splitlines(), new_text.splitlines(),
                                         "зараз", "після", lineterm="", n=0))
        if not diff:
            print("Налаштування вже застосовані, змін немає.")
        else:
            print("\nЗміни в конфігу:")
            for d in diff:
                if not d.startswith(("---", "+++")):
                    print("  " + d)
        if args.dry_run:
            return 0

        if args.record_sd and board.run("mount | grep -q /mnt/sdcard")[0] != 0:
            print("\nУВАГА: microSD не змонтована в /mnt/sdcard - запис не працюватиме, "
                  "поки не вставите картку.")

        if diff and not args.yes and not ask_yes("\nЗастосувати ці зміни?"):
            print("Скасовано.")
            return 0

        if diff:
            print("Локальна копія: " + save_local_backup(args.host, "factory.ini", current))
            print("Локальна копія: " + save_local_backup(
                args.host, "userdata.ini", board.read(USERDATA_INI)))

            if not board.make_writable(factory):
                print("\nКаталог %s лише для читання. Пишу тільки %s -\n"
                      "налаштування діятимуть до перезавантаження плати." %
                      (os.path.dirname(factory), USERDATA_INI))
                args.reboot = False
            else:
                if not board.exists(orig):
                    rc, _, err = board.run("cp -f '%s' '%s'" % (factory, orig))
                    if rc != 0:
                        print("Не вдалося зробити резервну копію на платі: " + err.strip())
                        return 1
                    print("Резервна копія на платі: " + orig)
                board.write(factory, new_text)
                print("Заводський конфіг оновлено (діятиме після кожного перезавантаження).")

        if args.reboot:
            # при завантаженні плата сама скопіює заводський конфіг у /userdata
            reboot_board(board)
            return 0

        # rkipc при зупинці перезаписує /userdata/rkipc.ini, тому спершу зупиняємо
        print("Зупиняю rkipc...")
        if not board.stop_rkipc():
            print("rkipc не зупиняється. Перезавантажте плату: python luckfox_meteor_setup.py --reboot")
            return 1
        board.write(USERDATA_INI, new_text)
        print("Конфіг записано. Запускаю rkipc...")
        if board.start_rkipc():
            print("rkipc працює.")
        else:
            print_status(board)
            print("rkipc не запустився. Найпростіше - перезавантажити плату:\n"
                  "  python luckfox_meteor_setup.py --reboot\n"
                  "Якщо й після цього немає картинки - поверніть заводські налаштування:\n"
                  "  python luckfox_meteor_setup.py --restore --reboot")
            return 1

        check = board.read(USERDATA_INI)
        if "H.264" not in check:
            print("УВАГА: після запуску rkipc конфіг не містить нових налаштувань. "
                  "Перезавантажте плату: python luckfox_meteor_setup.py --reboot")

        print("\nГотово. Відеопотоки:")
        print("  основний:  rtsp://%s/live/0" % args.host)
        print("  малий:     rtsp://%s/live/1" % args.host)
        print("Перевірити картинку: python meteor_detect.py --preview")
        return 0
    finally:
        board.close()


if __name__ == "__main__":
    sys.exit(main())
