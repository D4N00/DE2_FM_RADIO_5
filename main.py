import json
import time

import font_5x7
import font_profont12
import font_profont29
import framebuf
import splash_bitmap
import u8text
from gpio_devices import Button
from rotary import Rotary  # Rotary.RANGE_BOUNDED / RANGE_WRAP / RANGE_UNBOUNDED
from rotary_irq_rp2 import RotaryIRQ  # rotary encoder (works on Pico and ESP32)
from sh1106 import SH1106_I2C
from si4703_driver import Si4703

# Tuning encoder: CLK = GP14, DT = GP13, SW = GP12 (if it counts the wrong way, swap CLK and DT)
ENC_CLK = 14
ENC_DT = 13
ENC_SW = 12

# Volume encoder: CLK = GP17, DT = GP16, SW = GP15 (if it counts the wrong way, swap CLK and DT)
ENC2_CLK = 17
ENC2_DT = 16
ENC2_SW = 15

# Si4703 and OLED SH1106 128x64 share I2C0: SDA = GP4, SCL = GP5
SDA_PIN = 4
SCL_PIN = 5
RST_PIN = 2
INT_PIN = 3  # GPIO2 of the module; None when not wired
OLED_ADDR = 0x3C

FREQ_MIN = 875  # frequencies are kept in tenths of MHz (875 = 87.5 MHz)
FREQ_MAX = 1080


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):  # no file yet or a broken one
        return default


def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f)


def wrap(s, n):
    """Splits s into lines of at most n characters at spaces."""
    lines = [""]
    for w in s.split():
        if lines[-1] and len(lines[-1]) + 1 + len(w) > n:
            lines.append(w)
        else:
            lines[-1] = f"{lines[-1]} {w}".strip()
    return lines


# =====================================================================
#  Saved data
# =====================================================================
class Presets:
    """PREDVOLBY: COUNT slots stored in presets.json, each [freq * 10, name] or None."""

    FILE = "presets.json"
    COUNT = 10

    def __init__(self):
        slots = load_json(self.FILE, None)
        if not isinstance(slots, list) or len(slots) != self.COUNT:
            slots = [None] * self.COUNT
        self.slots: list = slots

    def save(self, index, freq10, name):
        self.slots[index] = [freq10, name]
        save_json(self.FILE, self.slots)

    def freq_of(self, index):
        """freq * 10 of the slot, None when the slot is empty."""
        slot = self.slots[index]
        return slot[0] if slot else None

    def items(self):
        """Menu rows like the Lopaka design: "P1  CRO RZ       94.6"."""
        return tuple(
            f"P{i + 1:<2} {p[1]:<12}{p[0] / 10:>6.1f}" if p else f"P{i + 1:<2} ---"
            for i, p in enumerate(self.slots)
        ) + ("ZPET",)

    def badge(self, freq10):
        """Badge for the main screen, e.g. "P3", or "" when freq is not a preset."""
        for i, p in enumerate(self.slots):
            if p and p[0] == freq10:
                return f"P{i + 1}"
        return ""


class StationList:
    """NALEZENE STANICE: result of the last AUTO HLEDANI, stored in stations.json."""

    FILE = "stations.json"

    def __init__(self):
        self.stations: list = load_json(self.FILE, [])  # [[freq_mhz, name], ...]

    def replace(self, stations):
        self.stations = stations
        save_json(self.FILE, stations)

    def freq_of(self, index):
        return round(self.stations[index][0] * 10)

    def items(self):
        """Menu rows like " 94.6 CRO RZ", ZPET at the end."""
        return tuple(f"{f:>5.1f} {n}" for f, n in self.stations) + ("ZPET",)


# =====================================================================
#  OLED screens (layouts from the Lopaka designs in pic/)
# =====================================================================
class Screens:
    MENU_VISIBLE = 5  # menu rows that fit on the screen
    RSSI_LEVELS = (10, 20, 30, 40)  # dBuV for 1..4 signal bars
    MUTE_ICON = (
        "...#.......",
        "..##.#...#.",
        "####..#.#..",
        "####...#...",
        "####..#.#..",
        "..##.#...#.",
        "...#.......",
    )

    def __init__(self, i2c):
        self.oled = SH1106_I2C(128, 64, i2c, addr=OLED_ADDR, rotate=180)  # display is mounted upside down

    @classmethod
    def rssi_bars(cls, rssi):
        return sum(1 for level in cls.RSSI_LEVELS if rssi >= level)

    def _header(self, title, freq):
        """Inverted top bar with a title on the left and the frequency on the right."""
        oled = self.oled
        oled.fill_rect(0, 0, 128, 10, 1)
        u8text.text(oled, font_5x7, 2, 8, title, 2)
        if freq is not None:
            u8text.text(oled, font_5x7, 77, 8, f"{freq:.1f} MHz", 2)

    def main(self, freq, volume, rssi, rds="", muted=False, preset="", stereo=False):
        oled = self.oled
        oled.fill(0)
        # preset badge, only when tuned to a saved preset
        if preset:
            oled.fill_rect(0, 0, u8text.width(font_5x7, preset) + 4, 9, 1)
            u8text.text(oled, font_5x7, 2, 7, preset, 2)
        u8text.text(oled, font_5x7, 19, 7, "STEREO" if stereo else "MONO")

        # volume; the mute icon replaces "VOL" when muted or at volume 0, the number stays visible
        vol_x = 58 + u8text.width(font_5x7, "VOL ")  # the number stays at the same x in both variants
        if muted or volume == 0:
            for y, row in enumerate(self.MUTE_ICON):
                for x, c in enumerate(row):
                    if c == "#":
                        oled.pixel(58 + x, 1 + y, 1)
        else:
            u8text.text(oled, font_5x7, 58, 7, "VOL")
        u8text.text(oled, font_5x7, vol_x, 7, str(volume))

        # signal bars, inactive ones are stub lines
        bars = self.rssi_bars(rssi)
        for i, (x, y, h) in enumerate(((110, 6, 2), (115, 4, 4), (120, 2, 6), (125, 0, 8))):
            if i < bars:
                oled.fill_rect(x, y, 3, h, 1)
            else:
                oled.hline(x, 7, 3, 1)

        oled.line(0, 11, 127, 11, 1)  # top_sep
        u8text.text(oled, font_profont29, 6, 34, f"{freq:.1f}")
        u8text.text(oled, font_profont12, 100, 35, "MHz")

        # scale 88..108 MHz, long ticks on even 4 MHz steps
        oled.line(4, 47, 123, 47, 1)
        for i, x in enumerate((7, 19, 30, 42, 53, 65, 77, 88, 100, 111, 123)):
            oled.line(x, 44 if i % 2 == 0 else 46, x, 47, 1)
        t = (freq - 87.5) / (108.0 - 87.5)
        x_point = round(4 + t * (123 - 4))
        for i in range(4):  # marker
            oled.hline(x_point - 3 + i, 39 + i, 7 - 2 * i, 1)

        # rds bar
        oled.fill_rect(0, 52, 128, 12, 1)
        u8text.text(oled, font_5x7, 3, 60, rds or "---", 2)
        oled.show()

    def menu(self, freq, selected, items, title):
        oled = self.oled
        oled.fill(0)
        self._header(title, freq)

        # first visible item, the list scrolls when the selection goes below the 5th row
        first = max(0, selected - self.MENU_VISIBLE + 1)
        for row in range(min(self.MENU_VISIBLE, len(items))):
            i = first + row
            y = 11 + row * 10
            if i == selected:
                oled.fill_rect(0, y, 122, 10, 1)
                u8text.text(oled, font_5x7, 3, y + 8, items[i], 2)
            else:
                u8text.text(oled, font_5x7, 3, y + 8, items[i])

        # scrollbar (whole track when everything fits on the screen)
        oled.line(126, 12, 126, 63, 1)
        if len(items) > self.MENU_VISIBLE:
            thumb_h = 52 * self.MENU_VISIBLE // len(items)
            thumb_y = 12 + first * (52 - thumb_h) // (len(items) - self.MENU_VISIBLE)
        else:
            thumb_h = 52
            thumb_y = 12
        oled.fill_rect(125, thumb_y, 3, thumb_h, 1)
        oled.show()

    def scan(self, frame, freq, count, name=""):
        oled = self.oled
        oled.fill(0)
        self._header("AUTO HLEDANI", None)

        # three rings, the one at `frame` jumps up (loading animation)
        for i in range(3):
            y = 26 if i == frame % 3 else 30
            oled.ellipse(52 + i * 12, y, 3, 3, 1)

        # freq + station name (if the station sends RDS)
        s = f"{freq:.1f} MHz {name}".strip()
        u8text.text(oled, font_5x7, (128 - u8text.width(font_5x7, s)) // 2, 47, s)
        u8text.text(oled, font_5x7, 34, 59, f"NALEZENO: {count}")
        oled.show()

    def rds(self, freq, rds):
        """RDS INFO: station name, radiotext, programme type and clock time."""
        oled = self.oled
        oled.fill(0)
        self._header("RDS", freq)
        u8text.text(oled, font_profont12, 2, 22, rds.ps_name or "---")

        # radiotext, 3 lines of 25 characters
        for i, line in enumerate(wrap(rds.rt_text(), 25)[:3]):
            u8text.text(oled, font_5x7, 2, 32 + i * 9, line)

        oled.hline(0, 53, 128, 1)
        u8text.text(oled, font_5x7, 2, 62, "PTY: " + rds.pty_name())
        if rds.ct:
            s = "CT " + rds.ct
            u8text.text(oled, font_5x7, 126 - u8text.width(font_5x7, s), 62, s)
        oled.show()

    def authors(self):
        """AUTORI: the splash screen bitmap (pic/splash_screen_8x.png)."""
        img = framebuf.FrameBuffer(
            bytearray(splash_bitmap.DATA), splash_bitmap.WIDTH, splash_bitmap.HEIGHT, framebuf.MONO_HLSB
        )
        self.oled.blit(img, 0, 0)
        self.oled.show()

    def off(self):
        self.oled.fill(0)
        self.oled.show()
        time.sleep_ms(200)
        self.oled.poweroff()


# =====================================================================
#  Application: encoders, buttons and the menu
# =====================================================================
class FmRadioApp:
    MENU_ITEMS = (
        "PREDVOLBY",
        "ULOZIT PREDVOLBU",
        "AUTO HLEDANI",
        "NALEZENE STANICE",
        "RDS INFO",
        "AUTORI",
        "ZPET",
    )
    RDS_WAIT_MS = 2000  # how long the scan waits for each station's name
    LONG_PRESS_MS = 1000  # holding encoder 1 longer than this = seek (README)

    # modes: None = main screen, "menu", "stations", "presets", "save", "rds", "authors"

    def __init__(self, radio: Si4703, screens: Screens):
        self.radio = radio
        self.screens = screens
        self.presets = Presets()
        self.station_list = StationList()

        self.tune_enc = RotaryIRQ(
            pin_num_clk=ENC_CLK,
            pin_num_dt=ENC_DT,
            half_step=True,
            min_val=FREQ_MIN,
            max_val=FREQ_MAX,
            range_mode=Rotary.RANGE_BOUNDED,
        )
        self.volume_enc = RotaryIRQ(
            pin_num_clk=ENC2_CLK,
            pin_num_dt=ENC2_DT,
            half_step=True,
            min_val=0,
            max_val=15,
            range_mode=Rotary.RANGE_BOUNDED,
        )
        self.menu_button = Button(ENC_SW)  # short press = menu, long press = seek
        self.press_start = None  # ticks_ms when encoder 1 was pressed on the main screen
        self.mute_button = Button(ENC2_SW)  # pressing the volume encoder toggles mute

        self.freq10 = FREQ_MIN  # tuned frequency * 10
        self.volume = 3  # start audible
        self.muted = False
        self.rssi = 0
        self.stereo = False
        self.last_rssi_read = 0

        self.mode = None
        self.menu_items = self.MENU_ITEMS
        self.menu_title = "MENU"
        self.selected = 0
        self.last_rds_version = -1
        self.last_rds_draw = 0

    # ---------------------------------------------------------------
    #  Radio helpers
    # ---------------------------------------------------------------
    def read_signal(self):
        """Updates RSSI and the stereo flag, True when the screen should change."""
        rssi = self.radio.get_rssi()  # reads all registers, STATUSRSSI bit 8 = ST (stereo)
        stereo = bool(self.radio.regs[Si4703.STATUSRSSI] & (1 << 8))
        changed = stereo != self.stereo or Screens.rssi_bars(rssi) != Screens.rssi_bars(self.rssi)
        self.rssi, self.stereo = rssi, stereo
        return changed

    def tune(self, freq10):
        self.freq10 = freq10
        self.radio.set_frequency(freq10 / 10)  # also resets the RDS data
        self.read_signal()

    def draw_main(self):
        self.screens.main(
            self.freq10 / 10,
            self.volume,
            self.rssi,
            self.radio.rds.ps_name,
            self.muted,
            self.presets.badge(self.freq10),
            self.stereo,
        )

    def draw_menu(self):
        self.screens.menu(self.freq10 / 10, self.selected, self.menu_items, self.menu_title)

    def seek(self):
        """Long press: seek up to the next station (wraps around the band)."""
        self.screens.main(self.freq10 / 10, self.volume, self.rssi, "HLEDAM...", self.muted, stereo=self.stereo)
        found, freq, _ = self.radio.seek(up=True, wrap=True)
        self.freq10 = round(freq * 10)
        # move the encoder too, otherwise the next step would tune back
        self.tune_enc.set(value=self.freq10)
        self.read_signal()
        if not found:
            print("Seek: no station found")
        self.draw_main()

    def scan(self):
        """Seeks through the whole band from 87.5 MHz up, returns [freq, name] pairs,
        or None when cancelled by pressing encoder 1 (checked between seeks, a seek in progress
        has to finish first).
        The screen is redrawn only between seeks: no I2C traffic during a seek (errata)."""
        radio = self.radio
        radio.set_frequency(87.5)
        stations = []
        self.menu_button.was_pressed()  # drop the press that started the scan
        self.screens.scan(0, 87.5, 0)
        for frame in range(1, 61):  # safety limit, the band never has that many stations
            found, freq, _ = radio.seek(up=True, wrap=False)
            if self.menu_button.was_pressed():
                return None
            if not found:  # SF/BL = 1 -> reached 108 MHz
                break
            self.screens.scan(frame, freq, len(stations) + 1)
            # wait for the RDS station name, stations without RDS cost the full timeout
            start = time.ticks_ms()
            while time.ticks_diff(time.ticks_ms(), start) < self.RDS_WAIT_MS:
                if radio.rds_update():
                    break
                if self.menu_button.was_pressed():
                    return None
                time.sleep_ms(20)
            stations.append([freq, radio.rds.ps_name])
            self.screens.scan(frame, freq, len(stations), radio.rds.ps_name)
        return stations

    # ---------------------------------------------------------------
    #  Mode switching
    # ---------------------------------------------------------------
    def open_list(self, mode, title, items):
        """Shows a menu list, the tuning encoder now counts its rows."""
        self.mode = mode
        self.menu_title = title
        self.menu_items = items
        self.selected = 0
        # lists scroll around: after the last row comes the first one and back
        self.tune_enc.set(min_val=0, max_val=len(items) - 1, value=0, range_mode=Rotary.RANGE_WRAP)
        self.draw_menu()

    def leave_menu(self, freq10=None):
        """Back to the main screen, retunes when freq10 is given."""
        if freq10 is not None:
            self.tune(freq10)
        self.mode = None
        # give the encoder back its frequency range
        self.tune_enc.set(min_val=FREQ_MIN, max_val=FREQ_MAX, value=self.freq10, range_mode=Rotary.RANGE_BOUNDED)
        self.draw_main()

    # ---------------------------------------------------------------
    #  One loop step per mode
    # ---------------------------------------------------------------
    def step_volume(self):
        """Volume encoder and mute button, work on every screen. True when something changed."""
        changed = False
        volume = self.volume_enc.value()
        if volume != self.volume:
            self.volume = volume
            self.radio.set_volume(volume)
            changed = True
        if self.mute_button.was_pressed():
            self.muted = not self.muted
            self.radio.set_mute(self.muted)
            changed = True
        return changed

    def step_main(self, redraw=False):
        freq10 = self.tune_enc.value()
        if freq10 != self.freq10:
            self.tune(freq10)
            redraw = True

        if time.ticks_diff(time.ticks_ms(), self.last_rssi_read) > 500:
            self.last_rssi_read = time.ticks_ms()
            if self.read_signal():
                redraw = True

        if self.radio.rds_update():
            print("RDS:", self.radio.rds.ps_name)
            redraw = True

        if redraw:
            self.draw_main()

        # encoder 1 button: the action is decided by how long it is held
        if self.menu_button.was_pressed():
            self.press_start = time.ticks_ms()
        if self.press_start is not None:
            if self.menu_button.is_pressed():
                if time.ticks_diff(time.ticks_ms(), self.press_start) > self.LONG_PRESS_MS:
                    self.press_start = None  # fire once, the release is then ignored
                    self.seek()
            else:  # released before LONG_PRESS_MS -> short press
                self.press_start = None
                self.open_list("menu", "MENU", self.MENU_ITEMS)

    def step_rds(self):
        """RDS INFO: live station data, a press goes back to the main screen."""
        rds = self.radio.rds
        self.radio.rds_update()
        now = time.ticks_ms()
        if rds.version != self.last_rds_version and time.ticks_diff(now, self.last_rds_draw) > 300:
            self.last_rds_version = rds.version
            self.last_rds_draw = now
            self.screens.rds(self.freq10 / 10, rds)
        if self.menu_button.was_pressed():
            self.leave_menu()

    def step_menu(self):
        # in the menu the tuning encoder moves the selection instead of tuning
        selected = self.tune_enc.value()
        if selected != self.selected:
            self.selected = selected
            self.draw_menu()

        if not self.menu_button.was_pressed():
            return
        item = self.menu_items[selected]
        if item == "ZPET":
            self.leave_menu(self.freq10)  # retune: a scan leaves the chip elsewhere
        elif self.mode == "menu":
            self.menu_choice(item)
        elif self.mode == "stations":
            self.leave_menu(self.station_list.freq_of(selected))
        elif self.mode == "presets":
            freq10 = self.presets.freq_of(selected)
            if freq10 is not None:  # empty slot: stay in the list
                self.leave_menu(freq10)
        elif self.mode == "save":
            self.presets.save(selected, self.freq10, self.radio.rds.ps_name)
            print(f"Saved P{selected + 1}:", self.presets.slots[selected])
            self.leave_menu()

    def menu_choice(self, item):
        if item == "AUTO HLEDANI":
            stations = self.scan()
            if stations is None:  # cancelled: back to the menu, the chip is left on another frequency
                print("Scan cancelled")
                self.tune(self.freq10)
                self.draw_menu()
                return
            print("Found:", stations)
            self.station_list.replace(stations)
            self.open_list("stations", "STANICE", self.station_list.items())
        elif item == "NALEZENE STANICE":
            # the saved list from the last scan, no need to scan again
            self.open_list("stations", "STANICE", self.station_list.items())
        elif item == "PREDVOLBY":
            self.open_list("presets", "PREDVOLBY", self.presets.items())
        elif item == "ULOZIT PREDVOLBU":
            self.open_list("save", "ULOZIT", self.presets.items())
        elif item == "AUTORI":
            self.mode = "authors"
            self.screens.authors()
        elif item == "RDS INFO":
            self.mode = "rds"
            self.last_rds_version = -1  # draw right away

    # ---------------------------------------------------------------
    def run(self):
        self.volume_enc.set(value=self.volume)
        self.radio.set_volume(self.volume)
        self.tune(self.tune_enc.value())
        self.draw_main()
        print("Press Ctrl+C to stop.")
        while True:
            volume_changed = self.step_volume()
            if self.mode is None:
                self.step_main(volume_changed)
            elif self.mode == "rds":
                self.step_rds()
            elif self.mode == "authors":
                if self.menu_button.was_pressed():  # any press goes back
                    self.leave_menu()
            else:
                self.step_menu()
            time.sleep_ms(20)


def main():
    # the Si4703 reset toggles SDA/SCL as GPIO, so begin() must run before the OLED is created
    radio = Si4703(sda=SDA_PIN, scl=SCL_PIN, rst=RST_PIN, int_pin=INT_PIN, debug=False)
    if not radio.begin():
        return
    screens = Screens(radio.i2c)
    try:
        FmRadioApp(radio, screens).run()
    except KeyboardInterrupt:
        print("\nProgram stopped. Exiting...")
        screens.off()


if __name__ == "__main__":
    main()
