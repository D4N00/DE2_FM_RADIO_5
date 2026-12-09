# =====================================================================
#  si4703.py - Si4703 FM receiver driver for MicroPython
#
#  Interface: 2-wire (I2C), address 0x10
#  Bus mode:  Busmode Select Method 1
#             on RST rising edge: GPIO3 = 0, SDIO = 0, SEN = 1 -> 2-wire
#  Clock:     internal oscillator, external 32.768 kHz crystal (XOSCEN = 1)
#
#  References:
#    Si4702/03-C19 datasheet Rev. 1.1 (4.9, 4.11, register map)
#    AN230 Programming Guide Rev. 0.9 (2.1, 3.2)
#
#  Classes:
#    Rds    - RDS decoder (station name, radiotext, PTY, clock time)
#    Si4703 - chip driver; owns an Rds object in radio.rds
#
#  Usage:
#    from si4703 import Si4703
#    radio = Si4703(sda=4, scl=5, rst=2, int_pin=3)
#    if radio.begin():
#        radio.set_volume(5)
#        radio.set_frequency(97.3)
#        radio.rds_update()          # call every ~20 ms
#        print(radio.rds.ps_name)
# =====================================================================

from machine import Pin, I2C
import time


# =====================================================================
#  RDS decoder
#  One group = blocks A..D (registers 0Ch..0Fh), new group every ~87.6 ms
#  Block B: [15:12] group type, [11] version A/B, [9:5] PTY
#    0A/0B  station name (PS), 4 segments x 2 chars in D
#    2A     radiotext, 16 segments x 4 chars in C + D
#    2B     radiotext, 16 segments x 2 chars in D
#    4A     clock time (CT)
# =====================================================================
class Rds:
    # programme type names (RDS, Europe)
    PTY_NAMES = (
        "---", "NEWS", "AFFAIRS", "INFO", "SPORT", "EDUCATE", "DRAMA", "CULTURE",
        "SCIENCE", "VARIED", "POP", "ROCK", "EASY", "LIGHT", "CLASSICS", "OTHER M",
        "WEATHER", "FINANCE", "CHILDREN", "SOCIAL", "RELIGION", "PHONE IN", "TRAVEL",
        "LEISURE", "JAZZ", "COUNTRY", "NATION M", "OLDIES", "FOLK M", "DOCUMENT",
        "TEST", "ALARM",
    )

    def __init__(self):
        self.ps_chars = bytearray(b"        ")   # station name, 8 chars
        self.rt_chars = bytearray(b" " * 64)     # radiotext, up to 64 chars
        self.version = 0                         # bumped on every change -> redraw
        self.reset()

    def reset(self):
        """Clear all data (call after retuning)."""
        self.ps_chars[:] = b"        "
        self._ps_segments = 0     # bit n = PS segment n received
        self.ps_name = ""         # set when all 4 segments arrived
        self.rt_chars[:] = b" " * 64
        self._rt_ab = -1          # radiotext A/B flag; flip = new text
        self.pty = 0              # programme type, index into PTY_NAMES
        self.ct = ""              # local time "HH:MM"
        self._last_group = None   # last (B, C, D), skips duplicates
        self.version += 1

    def pty_name(self):
        return self.PTY_NAMES[self.pty]

    def rt_text(self):
        """Radiotext as string, cut at 0x0D end marker."""
        end = self.rt_chars.find(b"\r")
        raw = self.rt_chars if end < 0 else self.rt_chars[:end]
        return "".join(chr(c) if 32 <= c < 127 else " " for c in raw).strip()

    def decode(self, b, c, d):
        """Process one group. Returns True when the station name changed."""
        group = (b, c, d)
        if group == self._last_group:      # RDSR stays high >= 40 ms
            return False
        self._last_group = group

        if (b >> 5) & 0x1F != self.pty:    # PTY in every group, B[9:5]
            self.pty = (b >> 5) & 0x1F
            self.version += 1

        if b >> 12 == 0:                   # group 0: station name
            return self._decode_ps(b, d)
        self._decode_other(b, c, d)
        return False

    def _decode_ps(self, b, d):
        seg = b & 0b11                     # B[1:0] segment 0..3
        self.ps_chars[seg * 2] = d >> 8
        self.ps_chars[seg * 2 + 1] = d & 0xFF
        self._ps_segments |= 1 << seg
        if self._ps_segments != 0b1111:    # wait for all 8 chars
            return False
        name = "".join(chr(c) if 32 <= c < 127 else " " for c in self.ps_chars).strip()
        if name == self.ps_name:
            return False
        self.ps_name = name
        self.version += 1
        return True

    def _decode_other(self, b, c, d):
        """Radiotext (group 2) and clock time (group 4A)."""
        group = b >> 12
        version_b = b & (1 << 11)
        if group == 2:
            ab = (b >> 4) & 1
            if ab != self._rt_ab:          # new text -> clear old one
                self._rt_ab = ab
                self.rt_chars[:] = b" " * 64
            seg = b & 0x0F                 # B[3:0] segment 0..15
            if version_b:                  # 2B: 2 chars in D
                self.rt_chars[seg * 2] = d >> 8
                self.rt_chars[seg * 2 + 1] = d & 0xFF
            else:                          # 2A: 4 chars in C + D
                self.rt_chars[seg * 4] = c >> 8
                self.rt_chars[seg * 4 + 1] = c & 0xFF
                self.rt_chars[seg * 4 + 2] = d >> 8
                self.rt_chars[seg * 4 + 3] = d & 0xFF
            self.version += 1
        elif group == 4 and not version_b:
            # hour = C[0] + D[15:12], minute = D[11:6], UTC in minutes
            utc = (((c & 1) << 4) | (d >> 12)) * 60 + ((d >> 6) & 0x3F)
            offset = (d & 0x1F) * 30       # D[4:0] local offset, half hours
            local = (utc - offset if d & 0x20 else utc + offset) % 1440   # D[5] sign
            new = "{:02d}:{:02d}".format(local // 60, local % 60)
            if new != self.ct:
                self.ct = new
                self.version += 1


# =====================================================================
#  Si4703 driver
# =====================================================================
class Si4703:
    ADDR = 0x10              # fixed 7-bit I2C address

    # register indexes in self.regs
    DEVICEID   = 0x00
    CHIPID     = 0x01
    POWERCFG   = 0x02
    CHANNEL    = 0x03
    SYSCONFIG1 = 0x04
    SYSCONFIG2 = 0x05
    SYSCONFIG3 = 0x06
    TEST1      = 0x07
    STATUSRSSI = 0x0A
    READCHAN   = 0x0B
    RDSA       = 0x0C
    RDSB       = 0x0D
    RDSC       = 0x0E
    RDSD       = 0x0F

    # band for BAND = 00, SPACE = 01 (Europe)
    BAND_BOTTOM_MHZ = 87.5
    BAND_TOP_MHZ    = 108.0
    SPACING_MHZ     = 0.1

    def __init__(self, sda=4, scl=5, rst=6, int_pin=7, i2c_id=0, debug=True):
        """Stores the config only; begin() talks to the chip."""
        self.sda_pin = sda
        self.scl_pin = scl
        self.rst_pin = rst
        self.i2c_id = i2c_id
        self.debug = debug       # print registers

        # module GPIO2 = STC interrupt; None -> poll over I2C
        self.int_pin = Pin(int_pin, Pin.IN, Pin.PULL_UP) if int_pin is not None else None

        self.i2c = None          # created in hw_reset()

        # register shadow 00h..0Fh
        # chip reads from 0Ah (0Ah..0Fh, 00h..09h), writes from 02h
        # -> always read-modify-write the whole set
        self.regs = [0] * 16

        self.rds = Rds()

    # -----------------------------------------------------------------
    #  Helpers
    # -----------------------------------------------------------------
    @staticmethod
    def show(name, value):
        """Print register as hex + binary nibbles (bits 15..0)."""
        b = '{:016b}'.format(value)
        print('{:<11} 0x{:04X}  {} {} {} {}'.format(name, value, b[0:4], b[4:8], b[8:12], b[12:16]))

    def _show(self, name, value):
        if self.debug:
            Si4703.show(name, value)

    def _chan_to_mhz(self, chan):
        return self.BAND_BOTTOM_MHZ + chan * self.SPACING_MHZ

    def _read_regs(self):
        """Read all 16 registers (32 bytes), high byte first."""
        data = self.i2c.readfrom(self.ADDR, 32)
        for i in range(16):
            reg = (0x0A + i) % 16                 # 0A..0F, 00..09
            self.regs[reg] = (data[2 * i] << 8) | data[2 * i + 1]

    def _write_regs(self):
        """Write registers 02h..07h (12 bytes)."""
        buf = bytearray(12)
        for i in range(6):
            value = self.regs[self.POWERCFG + i]
            buf[2 * i]     = value >> 8
            buf[2 * i + 1] = value & 0xFF
        self.i2c.writeto(self.ADDR, buf)

    # -----------------------------------------------------------------
    #  Step 1: reset + bus mode select (Method 1)
    # -----------------------------------------------------------------
    def hw_reset(self):
        rst = Pin(self.rst_pin, Pin.OUT, value=0)   # hold in reset, bus off
        Pin(self.scl_pin, Pin.OUT, value=1)         # SCLK high at RST edge
        Pin(self.sda_pin, Pin.OUT, value=0)         # SDIO low -> Method 1 (ignored START)
        time.sleep_ms(1)                            # RST low >= 100 us
        rst.value(1)                                # RST edge: GPIO3=0, SDIO=0, SEN=1 -> 2-wire
        time.sleep_ms(1)                            # hold >= 30 ns
        # pins back to I2C, SDIO released (looks like STOP, harmless)
        self.i2c = I2C(self.i2c_id, sda=Pin(self.sda_pin), scl=Pin(self.scl_pin), freq=100_000)

    def is_connected(self):
        found = self.i2c.scan()
        print('I2C devices:', [hex(a) for a in found])
        return self.ADDR in found

    # -----------------------------------------------------------------
    #  Steps 2 + 3: crystal on, configure, enable
    # -----------------------------------------------------------------
    def power_up(self):
        self._read_regs()
        self._show('DEVICEID', self.regs[self.DEVICEID])
        self._show('CHIPID', self.regs[self.CHIPID])

        # TEST1 (07h): XOSCEN = 1, [13:0] must be 0x0100 in powerdown
        #                         XOSCEN
        #                         |AHIZEN
        #                         ||  [13:0] = 0x0100
        self.regs[self.TEST1] = 0b1000_0001_0000_0000      # 0x8100
        self._write_regs()
        time.sleep_ms(500)                                 # crystal startup >= 500 ms

        self._read_regs()

        # SYSCONFIG1 (04h): STCIEN=1 (STC on GPIO2), RDS=1, DE=1 (50 us, Europe),
        #                   GPIO2=01 (interrupt)
        #                             RDSIEN,STCIEN,-,RDS | DE,AGCD,-,- | BLNDADJ,GPIO3 | GPIO2,GPIO1
        self.regs[self.SYSCONFIG1] = 0b0101_1000_0000_0100      # 0x5804

        # SYSCONFIG2 (05h): SEEKTH=25, BAND=00 (87.5-108), SPACE=01 (100 kHz), VOLUME=1
        #                             SEEKTH ............ BAND,SPACE  VOLUME
        self.regs[self.SYSCONFIG2] = 0b0001_1001_0001_0001      # 0x1911

        # SYSCONFIG3 (06h): VOLEXT=0, SKSNR=4, SKCNT=8 (seek quality limits)
        #                             SMUTER,SMUTEA,-,- | -,-,-,VOLEXT | SKSNR | SKCNT
        self.regs[self.SYSCONFIG3] = 0b0000_0000_0100_1000      # 0x0048

        # POWERCFG (02h): DMUTE=1 (sound on, inverted), ENABLE=1, DISABLE=0
        #                           DSMUTE,DMUTE,MONO,- | RDSM,SKMODE,SEEKUP,SEEK | -,DISABLE,-,- | -,-,-,ENABLE
        self.regs[self.POWERCFG] = 0b0100_0000_0000_0001      # 0x4001

        self._write_regs()                                 # config + enable in one write
        time.sleep_ms(110)                                 # powerup time

        # chip changes TEST1[13:0] to 0x3C04 -> always read before next write
        self._read_regs()
        if self.debug:
            print('After powerup:')
        for name, r in (('POWERCFG', self.POWERCFG), ('SYSCONFIG1', self.SYSCONFIG1),
                        ('SYSCONFIG2', self.SYSCONFIG2), ('TEST1', self.TEST1)):
            self._show(name, self.regs[r])

    def begin(self):
        """Reset + connection check + power up. True when ready."""
        self.hw_reset()
        if not self.is_connected():
            print('Si4703 not found at 0x10 - check wiring, power, pull-ups, SEN=1 and RST.')
            return False
        self.power_up()
        return True

    # -----------------------------------------------------------------
    #  STC handshake (Seek/Tune Complete)
    # -----------------------------------------------------------------
    def _wait_stc(self, timeout_ms=3000):
        """Wait for STC = 1. True on success.
        With int_pin: wait for GPIO2 low pulse, no I2C traffic (crystal errata).
        Without: poll STATUSRSSI bit 14."""
        start = time.ticks_ms()
        if self.int_pin is not None:
            while self.int_pin.value() == 1:
                if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                    break
            else:
                return True                        # pulse arrived
            self._read_regs()                      # timeout: check STC over I2C
            if self.regs[self.STATUSRSSI] & (1 << 14):
                print('Timeout: STC = 1 but no GPIO2 pulse - check GPIO2 wire.')
                return True
            print('Timeout: tune/seek not completed (STC = 0).')
            return False
        while True:
            time.sleep_ms(40)
            self._read_regs()
            if self.regs[self.STATUSRSSI] & (1 << 14):
                return True
            if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                print('Timeout: tune/seek not completed (STC = 0).')
                return False

    def _wait_stc_clear(self, timeout_ms=1000):
        """After TUNE/SEEK = 0, wait for STC = 0."""
        start = time.ticks_ms()
        while True:
            self._read_regs()
            if not self.regs[self.STATUSRSSI] & (1 << 14):
                return True
            if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                print('Timeout clearing STC')
                return False

    # -----------------------------------------------------------------
    #  Tuning
    # -----------------------------------------------------------------
    def set_frequency(self, mhz):
        """Tune to mhz. True on success."""
        if not self.BAND_BOTTOM_MHZ <= mhz <= self.BAND_TOP_MHZ:
            print('Frequency out of band 87.5-108 MHz')
            return False

        chan = round((mhz - self.BAND_BOTTOM_MHZ) / self.SPACING_MHZ)   # f = 87.5 + CHAN * 0.1

        # CHANNEL (03h): [15] TUNE, [9:0] CHAN
        self._read_regs()
        self.regs[self.CHANNEL] = (1 << 15) | chan     # TUNE = 1 -> start
        self._show('CHANNEL', self.regs[self.CHANNEL])
        self._write_regs()

        ok = self._wait_stc()

        self._read_regs()
        self.regs[self.CHANNEL] &= 0b0111_1111_1111_1111   # TUNE = 0 (also on failure)
        self._write_regs()
        self._wait_stc_clear()

        self.rds.reset()                               # new station
        if not ok:
            print('Tuning to {:.1f} MHz failed.'.format(mhz))
        return ok

    def seek(self, up=True, wrap=True):
        """Seek next station. up: direction; wrap: continue at band end.
        Returns (found, freq_mhz, rssi)."""
        # POWERCFG (02h): [10] SKMODE (0 = wrap), [9] SEEKUP, [8] SEEK
        self._read_regs()
        if wrap:
            self.regs[self.POWERCFG] &= ~(1 << 10)     # SKMODE = 0
        else:
            self.regs[self.POWERCFG] |= (1 << 10)      # SKMODE = 1
        if up:
            self.regs[self.POWERCFG] |= (1 << 9)       # SEEKUP = 1
        else:
            self.regs[self.POWERCFG] &= ~(1 << 9)      # SEEKUP = 0
        self.regs[self.POWERCFG] |= (1 << 8)           # SEEK = 1 -> start
        self._show('POWERCFG', self.regs[self.POWERCFG])
        self._write_regs()

        ok = self._wait_stc(timeout_ms=15000)          # full band can take ~12 s

        # read result before clearing SEEK (SF/BL clears with STC)
        # SF/BL (0Ah bit 13): 1 = nothing found / band limit
        self._read_regs()
        found = ok and not (self.regs[self.STATUSRSSI] & (1 << 13))
        freq  = self._chan_to_mhz(self.regs[self.READCHAN] & 0b11_1111_1111)   # seek updates READCHAN only
        rssi  = self.regs[self.STATUSRSSI] & 0xFF

        self.regs[self.POWERCFG] &= ~(1 << 8)          # SEEK = 0
        self._write_regs()
        self._wait_stc_clear()
        self.rds.reset()

        if found:
            print('Station: {:.1f} MHz  RSSI {} dBuV'.format(freq, rssi))
        elif ok:
            print('Nothing found (SF/BL = 1), at {:.1f} MHz'.format(freq))
        else:
            print('Seek failed, at {:.1f} MHz'.format(freq))
        return found, freq, rssi

    # -----------------------------------------------------------------
    #  Volume, mute, status
    # -----------------------------------------------------------------
    def set_volume(self, vol):
        """Volume 0..15 (0 = silent)."""
        vol = max(0, min(15, vol))                     # keep within bits 3:0
        self._read_regs()
        self.regs[self.SYSCONFIG2] &= 0b1111_1111_1111_0000
        self.regs[self.SYSCONFIG2] |= vol
        self._write_regs()

    def set_mute(self, muted):
        """POWERCFG bit 14 DMUTE: 0 = muted, 1 = sound on (inverted)."""
        self._read_regs()
        if muted:
            self.regs[self.POWERCFG] &= ~(1 << 14)
        else:
            self.regs[self.POWERCFG] |= 1 << 14
        self._write_regs()

    def get_frequency(self):
        """Tuned frequency in MHz (READCHAN, valid after seek too)."""
        self._read_regs()
        return self._chan_to_mhz(self.regs[self.READCHAN] & 0b11_1111_1111)

    def get_rssi(self):
        """Signal strength in dBuV (STATUSRSSI bits 7:0)."""
        self._read_regs()
        return self.regs[self.STATUSRSSI] & 0xFF

    def status(self):
        """Print and return (freq_mhz, rssi, stereo)."""
        self._read_regs()
        s = self.regs[self.STATUSRSSI]                 # [8] stereo, [7:0] RSSI
        freq = self._chan_to_mhz(self.regs[self.READCHAN] & 0b11_1111_1111)
        rssi = s & 0xFF
        stereo = bool(s & (1 << 8))
        print('Frequency: {:.1f} MHz  RSSI: {} dBuV  Stereo: {}'.format(
            freq, rssi, 'yes' if stereo else 'no'))
        self._show('STATUSRSSI', s)
        return freq, rssi, stereo

    # -----------------------------------------------------------------
    #  RDS
    # -----------------------------------------------------------------
    def rds_update(self):
        """Pass a new RDS group to self.rds if RDSR = 1. Call every ~20 ms.
        True when the station name changed."""
        self._read_regs()
        if not self.regs[self.STATUSRSSI] & (1 << 15):  # RDSR
            return False
        return self.rds.decode(self.regs[self.RDSB], self.regs[self.RDSC], self.regs[self.RDSD])
