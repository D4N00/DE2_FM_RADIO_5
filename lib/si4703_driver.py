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
#  RDS data decoder
#
#  RDS (Radio Data System) is a digital signal an FM station broadcasts
#  alongside the audio, on a 57 kHz subcarrier at 1187.5 bit/s.
#
#  STRUCTURE: GROUP = 4 BLOCKS
#  Data is sent in GROUPS. Each group has 4 BLOCKS: A, B, C, D.
#  Block = 16 data bits + 10 check bits = 26 bits.
#  Group = 4 x 26 = 104 bits  
#
#
#  Block A - PI code: unique station ID (not used)
#  Block B - same layout in every group:
#
#    bit: 15 14 13 12 | 11  | 10 | 9  8  7  6  5 | 4  3  2  1  0
#         group type  | A/B | TP |      PTY      | depends on group type
#
#      group type (4 b)  0..15, defines what blocks C and D carry
#      A/B (1 b)         group version (0 = A, 1 = B)
#      TP  (1 b)         station broadcasts traffic info
#      PTY (5 b)         programme type 0..31 (news, pop, sport...)
#      bits 4:0          meaning depends on group type 
#
#  Blocks C, D - data, meaning defined by the group type
#
#  DECODED GROUPS
#    0A / 0B  PS  station name, 8 chars  = 4 segments x 2 chars in D
#    2A       RT  radiotext, 64 chars    = 16 segments x 4 chars in C + D
#    2B       RT  radiotext, 32 chars    = 16 segments x 2 chars in D
#    4A       CT  clock time 
#  Longer data never arrives at once - the receiver assembles it from segments.
#
#  RDS IN Si4703
#    04h bit 12 RDS   = 1  enables RDS reception (set in power_up())
#    02h bit 11 RDSM  = 0  standard mode: RDSR is set only for groups
#                          without uncorrectable errors
#    0Ah bit 15 RDSR       "RDS ready" - a new group is available,
#                          stays high for at least 40 ms
#    0Ch..0Fh RDSA..RDSD   blocks A..D of the last received group
#  Si4703.rds_update() reads the registers every ~20 ms and, when
#  RDSR = 1, calls decode(B, C, D). 
# =====================================================================
class Rds:
    # Programme type names, 5 bits -> 0..31,
    
    PTY_NAMES = (
        "---", "NEWS", "AFFAIRS", "INFO", "SPORT", "EDUCATE", "DRAMA", "CULTURE",
        "SCIENCE", "VARIED", "POP", "ROCK", "EASY", "LIGHT", "CLASSICS", "OTHER M",
        "WEATHER", "FINANCE", "CHILDREN", "SOCIAL", "RELIGION", "PHONE IN", "TRAVEL",
        "LEISURE", "JAZZ", "COUNTRY", "NATION M", "OLDIES", "FOLK M", "DOCUMENT",
        "TEST", "ALARM",
    )

    # -----------------------------------------------------------------
    #  Constructor
    #  bytearray = mutable array of bytes, changeable one byte at a time -
    #  characters arrive in segments at different positions.
    #  Spaces = not received yet.
    # -----------------------------------------------------------------
    def __init__(self):
        self.ps_chars = bytearray(b"        ")   # station name, 8 bytes
        self.rt_chars = bytearray(b" " * 64)     # radiotext, 64 bytes
        self.version = 0                         # change counter -> screen redraws
        self.reset()                             # remaining attributes 

    # -----------------------------------------------------------------
    #  reset() - called after every retune: old station data is invalid
    #  [:] = overwrite the existing array in place (no new object)
    # -----------------------------------------------------------------
    def reset(self):
        """Clear all data (call after retuning)."""
        self.ps_chars[:] = b"        "     # clear name
        self._ps_segments = 0              # bit mask of received PS segments: bit n = segment n
        self.ps_name = ""                  # finished name, only when all 4 segments arrived
        self.rt_chars[:] = b" " * 64       # clear radiotext
        self._rt_ab = -1                   # last A/B flag; -1 = none yet (valid values are 0/1)
        self.pty = 0                       # programme type
        self.ct = ""                       # local time "HH:MM"
        self._last_group = None            # last processed (B, C, D) - skips duplicates
        self.version += 1                  # change -> screen shows empty data

    def pty_name(self):
        return self.PTY_NAMES[self.pty]    # PTY 

    # -----------------------------------------------------------------
    #  rt_text() - radiotext as a string
    #  The station may end the text with 0x0D (\r) when it is shorter
    #  than 64. Only printable ASCII 32..126 passes; RDS encodes accented
    #  letters with its own table, those become spaces.
    # -----------------------------------------------------------------
    def rt_text(self):
        """Radiotext as string, cut at 0x0D end marker."""
        end = self.rt_chars.find(b"\r")                          # end marker position, -1 = none
        raw = self.rt_chars if end < 0 else self.rt_chars[:end]  # cut at the end of text
        return "".join(chr(c) if 32 <= c < 127 else " " for c in raw).strip()   # bytes -> text

    # -----------------------------------------------------------------
    #  decode() - process one group (blocks B, C, D; A is not used)
    #  Returns True only when the station name changed.
    # -----------------------------------------------------------------
    def decode(self, b, c, d):
        """Process one group. Returns True when the station name changed."""
        # RDSR stays high >= 40 ms, rds_update() reads every 20 ms -> the
        # same group may arrive twice.
        group = (b, c, d)
        if group == self._last_group:      # same group as last time -> skip
            return False
        self._last_group = group

        # PTY is in every group, B[9:5]. 
        if (b >> 5) & 0x1F != self.pty:    # programme type changed?
            self.pty = (b >> 5) & 0x1F
            self.version += 1

        # Group type = B[15:12]; >
        if b >> 12 == 0:                   # group 0: station name
            return self._decode_ps(b, d)
        self._decode_other(b, c, d)        # group 2 or 4 (others are ignored)
        return False

    # -----------------------------------------------------------------
    #  _decode_ps() - group 0A/0B: station name (PS), 8 characters
    #  Sent in 4 segments of 2 characters:
    #    segment 0 -> chars 0,1   segment 1 -> chars 2,3
    #    segment 2 -> chars 4,5   segment 3 -> chars 6,7
    #  Segment number = B[1:0], two chars = block D 
    # -----------------------------------------------------------------
        def _decode_ps(self, b, d):
        seg = b & 0b11                     # B[1:0] -> segment number 0..3
        self.ps_chars[seg * 2] = d >> 8           # high byte of D -> 1st char of segment
        self.ps_chars[seg * 2 + 1] = d & 0xFF     # low byte of D -> 2nd char of segment

        # Remember which segment arrived
        self._ps_segments |= 1 << seg
        if self._ps_segments != 0b1111:    # not all 4 segments yet -> don't show a partial name
            return False

        name = "".join(chr(c) if 32 <= c < 127 else " " for c in self.ps_chars).strip()   # bytes -> text
        if name == self.ps_name:           # station repeats its name constantly -> nothing new
            return False
        self.ps_name = name                # new name
        self.version += 1
        return True                        # main program redraws the name

    # -----------------------------------------------------------------
    #  _decode_other() - group 2 (radiotext) and 4A (clock time)
    # -----------------------------------------------------------------
    def _decode_other(self, b, c, d):
        """Radiotext (group 2) and clock time (group 4A)."""
        group = b >> 12                    # group type 0..15
        version_b = b & (1 << 11)          # B[11]: 0 = version A, 2048 = version B (if only needs != 0)

        # -------------------------------------------------------------
        #  Group 2: RadioText
        #  B[4]   text A/B flag - when the station flips it, a NEW text
        #         starts (e.g. next song) -> the old one must be cleared
        #  B[3:0] segment number 0..15
        #  2A: 4 chars in C + D, position seg*4  -> max 64 chars
        #  2B: 2 chars in D,     position seg*2  -> max 32 chars (C = PI again)
        #  Text is shown as it arrives, no waiting for all segments.
        # -------------------------------------------------------------
        if group == 2:
            ab = (b >> 4) & 1                  # B[4] -> 0 or 1
            if ab != self._rt_ab:              # new text (on the first group _rt_ab = -1)
                self._rt_ab = ab
                self.rt_chars[:] = b" " * 64   # clear old text
            seg = b & 0x0F                     # B[3:0] -> segment 0..15 (0x0F = 0b1111)
            if version_b:                      # 2B: 2 chars in block D
                self.rt_chars[seg * 2] = d >> 8
                self.rt_chars[seg * 2 + 1] = d & 0xFF
            else:                              # 2A: 4 chars in blocks C and D
                self.rt_chars[seg * 4] = c >> 8           # 1st char (high byte of C)
                self.rt_chars[seg * 4 + 1] = c & 0xFF     # 2nd char (low byte of C)
                self.rt_chars[seg * 4 + 2] = d >> 8       # 3rd char (high byte of D)
                self.rt_chars[seg * 4 + 3] = d & 0xFF     # 4th char (low byte of D)
            self.version += 1                  # text may have changed

        # -------------------------------------------------------------
        #  Group 4A: clock time (CT), sent once a minute
        #    block B bits 1:0   MJD (date, top 2 bits)      - unused
        #    block C bits 15:1  MJD (date, low 15 bits)     - unused
        #    block C bit 0      hour bit 4
        #    block D bits 15:12 hour bits 3:0
        #    block D bits 11:6  minute (6 bits)
        #    block D bit 5      offset sign (1 = minus)
        #    block D bits 4:0   local time offset in half hours
        # -------------------------------------------------------------
        elif group == 4 and not version_b:
            utc = (((c & 1) << 4) | (d >> 12)) * 60 + ((d >> 6) & 0x3F)   # UTC in minutes since midnight (0x3F = 6 minute bits)
            offset = (d & 0x1F) * 30           # D[4:0] half hours -> minutes 
            local = (utc - offset if d & 0x20 else utc + offset) % 1440   # D[5] sign (0x20 = bit 5); % 1440 = wrap past midnight
            new = "{:02d}:{:02d}".format(local // 60, local % 60)         # minutes -> "HH:MM", 02d pads with zero
            if new != self.ct:                 # time changed?
                self.ct = new
                self.version += 1

# =====================================================================
#  Si4703 - FM receiver chip driver 
#
#
#  REGISTER MAP: 16 registers x 16 bits (00h..0Fh)
#    00h DEVICEID    part number, manufacturer ID          (read only)
#    01h CHIPID      revision, device, firmware            (read only)
#    02h POWERCFG    enable, mute, seek control            (read/write)
#    03h CHANNEL     TUNE bit + channel number             (read/write)
#    04h SYSCONFIG1  RDS, de-emphasis, interrupts, GPIOs   (read/write)
#    05h SYSCONFIG2  seek threshold, band, spacing, volume (read/write)
#    06h SYSCONFIG3  seek quality limits, volume range     (read/write)
#    07h TEST1       crystal oscillator enable             (read/write)
#    08h, 09h        reserved                              (do not write)
#    0Ah STATUSRSSI  RDSR, STC, SF/BL, stereo, RSSI        (read only)
#    0Bh READCHAN    currently tuned channel               (read only)
#    0Ch..0Fh        RDSA..RDSD, RDS blocks A..D           (read only)
#
#  HOW THE CHIP IS ACCESSED (I2C)
#  A single register can't be
#  read or written on its own:
#    READ  always starts at 0Ah: 0Ah..0Fh, then wraps to 00h..09h
#    WRITE always starts at 02h: 02h, 03h, ... as many as bytes sent
#  Each register = 2 bytes, high byte first.
#  -> The driver keeps a copy of all 16 registers in RAM (self.regs),
#     and every change is READ -> MODIFY bits -> WRITE (read-modify-write).
#
#  POWER-UP SEQUENCE (datasheet 4.9, 4.11; AN230 2.1)
#    1. reset + bus mode select    hw_reset()
#    2. crystal oscillator on      TEST1 XOSCEN = 1, wait >= 500 ms
#    3. configure + enable         SYSCONFIG1..3, POWERCFG ENABLE = 1, wait 110 ms
#
#  TUNE / SEEK HANDSHAKE
#    Pico: TUNE/SEEK = 1  ->  chip works  ->  chip: STC = 1 (+ GPIO2 pulse)
#    Pico: TUNE/SEEK = 0  ->  chip: STC = 0  ->  ready for the next command
#    The chip ignores new commands while STC = 1.
#
#  BAND (BAND = 00, SPACE = 01, Europe)
#    frequency = 87.5 MHz + CHAN x 0.1 MHz,  CHAN = 0..205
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

    # band for BAND = 00, SPACE = 01 (Europe); must match SYSCONFIG2
    BAND_BOTTOM_MHZ = 87.5   # channel 0
    BAND_TOP_MHZ    = 108.0  # channel 205
    SPACING_MHZ     = 0.1    # 100 kHz between channels

    # -----------------------------------------------------------------
    #  Constructor - stores the configuration only, no communication.
    #  Pin NUMBERS are stored, not Pin objects: the reset needs SDA/SCL
    #  as plain GPIO first, and the I2C object can exist only after it.
    # -----------------------------------------------------------------
    def __init__(self, sda=4, scl=5, rst=6, int_pin=7, i2c_id=0, debug=True):
        """Stores the config only; begin() talks to the chip."""
        self.sda_pin = sda           # SDIO pin number (I2C data)
        self.scl_pin = scl           # SCLK pin number (I2C clock)
        self.rst_pin = rst           # RST pin number
        self.i2c_id = i2c_id         # hardware I2C block
        self.debug = debug           # True = print registers via _show()

        # Module GPIO2 = STC interrupt output: idle HIGH (pull-up), the chip
        # pulls it LOW for ~5 ms when tune/seek is done. None -> poll over I2C.
        self.int_pin = Pin(int_pin, Pin.IN, Pin.PULL_UP) if int_pin is not None else None

        self.i2c = None              # created in hw_reset(), after bus mode select

        # register shadow 00h..0Fh
        
        self.regs = [0] * 16         # 16 zeros

        self.rds = Rds()             

    # =================================================================
    #  Helpers
    # =================================================================
    # @staticmethod = no self, uses no object data; callable without an
    # object 
    @staticmethod
    def show(name, value):
        """Print register as hex + binary nibbles (bits 15..0)."""
        b = '{:016b}'.format(value)  # binary, 16 chars, zero padded -> b[0] = bit 15
        print('{:<11} 0x{:04X}  {} {} {} {}'.format(name, value, b[0:4], b[4:8], b[8:12], b[12:16]))
        # {:<11} name left aligned, 11 wide | {:04X} 4 hex digits | then 4 nibbles

    def _show(self, name, value):
        if self.debug:               
            Si4703.show(name, value)

    def _chan_to_mhz(self, chan):
        return self.BAND_BOTTOM_MHZ + chan * self.SPACING_MHZ   # channel number -> MHz

    # -----------------------------------------------------------------
    #  _read_regs() - read all 16 registers into self.regs
    #  The chip sends 32 bytes starting at 0Ah. (0x0A + i) % 16 maps
    #  the i-th received register to its index
    #  Two bytes -> one 16-bit value
    # -----------------------------------------------------------------
    def _read_regs(self):
        """Read all 16 registers (32 bytes), high byte first."""
        data = self.i2c.readfrom(self.ADDR, 32)       # 16 registers x 2 bytes
        for i in range(16):
            reg = (0x0A + i) % 16                     # 0A..0F
            self.regs[reg] = (data[2 * i] << 8) | data[2 * i + 1]   # high byte << 8 | low byte

    # -----------------------------------------------------------------
    #  _write_regs() - write registers 02h..07h
    #  Writing always starts at 02h. 08h/09h are reserved, 0Ah..0Fh are
    #  read only -> 6 registers = 12 bytes. Each value is split:
    #    value >> 8   = high byte (bits 15..8)
    #    value & 0xFF = low byte  (bits 7..0)
    #  bytearray: I2C needs a byte buffer, a list is not accepted.
    # -----------------------------------------------------------------
    def _write_regs(self):
        """Write registers 02h..07h (12 bytes)."""
        buf = bytearray(12)                           # 12 zero bytes
        for i in range(6):
            value = self.regs[self.POWERCFG + i]      # 02h + i -> 02h..07h
            buf[2 * i]     = value >> 8               # high byte
            buf[2 * i + 1] = value & 0xFF             # low byte
        self.i2c.writeto(self.ADDR, buf)              # one I2C transaction

    # =================================================================
    #  Step 1: reset + bus mode select (Busmode Select Method 1)
    #  The chip picks its bus mode on the RST rising edge from its pins:
    #    GPIO3 = 0  -> Method 1   
    #    SDIO  = 0  -> Method 1
    #    SEN   = 1  -> 2-wire (I2C)
    #    Method 1 is the only option 
    #  
    # =================================================================
    def hw_reset(self):
        rst = Pin(self.rst_pin, Pin.OUT, value=0)   # hold in reset, bus off; registers to defaults 
        Pin(self.scl_pin, Pin.OUT, value=1)         # SCLK high at RST edge
        Pin(self.sda_pin, Pin.OUT, value=0)         # SDIO low -> Method 1 (ignored START)
        time.sleep_ms(1)                            # RST low >= 100 us
        rst.value(1)                                # RST edge: GPIO3=0, SDIO=0, SEN=1 -> 2-wire
        time.sleep_ms(1)                            # hold >= 30 ns
        # pins back to I2C, SDIO released 
        self.i2c = I2C(self.i2c_id, sda=Pin(self.sda_pin), scl=Pin(self.scl_pin), freq=100_000)   # 100 kHz

    def is_connected(self):
        found = self.i2c.scan()                     # addresses that answered (ACK)
        print('I2C devices:', [hex(a) for a in found])
        return self.ADDR in found                   # 0x10 present = 2-wire mode was selected

    # =================================================================
    #  Steps 2 + 3: crystal on, configure, enable
    # =================================================================
    def power_up(self):
        self._read_regs()                                  # chip is in powerdown, registers readable
        self._show('DEVICEID', self.regs[self.DEVICEID])   # communication check
        self._show('CHIPID', self.regs[self.CHIPID])

        # -------------------------------------------------------------
        #  Step 2: TEST1 (07h) - crystal oscillator
        #    bit 15    XOSCEN = 1  internal oscillator with external 32.768 kHz crystal
        #    bit 14    AHIZEN = 0  audio outputs not high impedance
        #    bits 13:0 = 0x0100    reserved, required value in powerdown (AN230 3.2.2)
        # -------------------------------------------------------------
        #                         XOSCEN
        #                         |AHIZEN
        #                         ||  
        self.regs[self.TEST1] = 0b1000_0001_0000_0000      # 0x8100
        self._write_regs()                                 # 02h..06h are written back unchanged
        time.sleep_ms(500)                                 # crystal startup >= 500 ms before ENABLE

        self._read_regs()                                 

        # -------------------------------------------------------------
        #  Step 3: configuration
        #  SYSCONFIG1 (04h)
        #    bit 15   RDSIEN  = 0   no interrupt for RDS (polled)
        #    bit 14   STCIEN  = 1   interrupt on GPIO2 when tune/seek is done
        #    bit 12   RDS     = 1   RDS reception on
        #    bit 11   DE      = 1   de-emphasis 50 us (Europe)
        #    bit 10   AGCD    = 0   automatic gain control on
        #    bits 7:6 BLNDADJ = 00  stereo/mono blend threshold, default
        #    bits 5:4 GPIO3   = 00  ignored, GPIO3 belongs to the crystal
        #    bits 3:2 GPIO2   = 01  GPIO2 = interrupt output (STC)
        #    bits 1:0 GPIO1   = 00  unused
        # -------------------------------------------------------------
        #                             
        self.regs[self.SYSCONFIG1] = 0b0101_1000_0000_0100      # 0x5804

        # -------------------------------------------------------------
        #  SYSCONFIG2 (05h)
        #    bits 15:8 SEEKTH = 0001_1001 (25)  min. RSSI for seek to stop
        #    bits 7:6  BAND   = 00    87.5-108 MHz
        #    bits 5:4  SPACE  = 01    100 kHz spacing (Europe)
        #    bits 3:0  VOLUME = 0001  volume 1 of 15 (0 = muted)
        # -------------------------------------------------------------
                                
        self.regs[self.SYSCONFIG2] = 0b0001_1001_0001_0001      # 0x1911

        # -------------------------------------------------------------
        #  SYSCONFIG3 (06h)
        #    bits 15:12 SMUTER, SMUTEA = 0  softmute rate/attenuation, default
        #    bit 8      VOLEXT = 0     1 = whole volume range 30 dB quieter
        #    bits 7:4   SKSNR  = 0100  min. signal/noise ratio for seek
        #    bits 3:0   SKCNT  = 1000  max. FM impulse count for seek
        #  SKSNR + SKCNT reduce false seek stops on noise.
        # -------------------------------------------------------------
        
        self.regs[self.SYSCONFIG3] = 0b0000_0000_0100_1000      # 0x0048

        # -------------------------------------------------------------
        #  POWERCFG (02h) - enable the chip
        #    bit 15 DSMUTE  = 0  softmute on (quieter noise on weak signal)
        #    bit 14 DMUTE   = 1  1 = mute DISABLED = sound on 
        #    bit 13 MONO    = 0  stereo allowed
        #    bit 11 RDSM    = 0  RDS standard mode
        #    bit 10 SKMODE  = 0  seek wraps at band end
        #    bit 9  SEEKUP  = 0  seek direction (set in seek())
        #    bit 8  SEEK    = 0  no seek now
        #    bit 6  DISABLE = 0  } ENABLE = 1 + DISABLE = 0 -> power up
        #    bit 0  ENABLE  = 1  }
        # -------------------------------------------------------------
   
        self.regs[self.POWERCFG] = 0b0100_0000_0000_0001      # 0x4001

        self._write_regs()                                 # config + enable in one write
        time.sleep_ms(110)                                 # powerup time (datasheet)

        # chip changes TEST1[13:0] to 0x3C04 -> always read before next write
        self._read_regs()
        if self.debug:
            print('After powerup:')
        for name, r in (('POWERCFG', self.POWERCFG), ('SYSCONFIG1', self.SYSCONFIG1),
                        ('SYSCONFIG2', self.SYSCONFIG2), ('TEST1', self.TEST1)):   # (name, index) pairs
            self._show(name, self.regs[r])

    def begin(self):
        """Reset + connection check + power up. True when ready."""
        self.hw_reset()                              # step 1
        if not self.is_connected():                  # no answer at 0x10 -> stop before I2C errors
            print('Si4703 not found at 0x10 - check wiring, power, pull-ups, SEN=1 and RST.')
            return False
        self.power_up()                              # steps 2 + 3
        return True

    # =================================================================
    #  STC = STATUSRSSI (0Ah) bit 14. The chip clears STC only after the
    #  Pico clears TUNE/SEEK, and accepts no new command while STC = 1.
    #  Crystal errata: I2C traffic during tune/seek can disturb the
    #  crystal -> waiting on the GPIO2 pin is better than polling.
    # =================================================================
    def _wait_stc(self, timeout_ms=3000):
        """Wait for STC = 1. True on success.
        With int_pin: wait for GPIO2 low pulse, no I2C traffic (crystal errata).
        Without: poll STATUSRSSI bit 14."""
        start = time.ticks_ms()                      # ticks_diff handles counter overflow
        if self.int_pin is not None:
            while self.int_pin.value() == 1:        
                if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                    break                            # timeout
            else:
                return True                          # pulse arrived
            self._read_regs()                        # timeout: check STC over I2C
            if self.regs[self.STATUSRSSI] & (1 << 14):   # STC = 1: done, pulse lost
                print('Timeout: STC = 1 but no GPIO2 pulse - check GPIO2 wire.')
                return True
            print('Timeout: tune/seek not completed (STC = 0).')
            return False
        while True:                                  # no pin: polling
            time.sleep_ms(40)
            self._read_regs()
            if self.regs[self.STATUSRSSI] & (1 << 14):   # 1 << 14 = mask of bit 14 (STC)
                return True
            if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                print('Timeout: tune/seek not completed (STC = 0).')
                return False

    def _wait_stc_clear(self, timeout_ms=1000):
        """After TUNE/SEEK = 0, wait for STC = 0."""   
        start = time.ticks_ms()
        while True:
            self._read_regs()
            if not self.regs[self.STATUSRSSI] & (1 << 14):   # STC = 0 -> ready
                return True
            if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:   # never hang forever
                print('Timeout clearing STC')
                return False

    # =================================================================
    #  Tuning
    #  CHANNEL (03h):
    #    bit 15     TUNE  1 = start tuning
    #    bits 14:10 -     reserved, 0
    #    bits 9:0   CHAN  channel number
    # =================================================================
    def set_frequency(self, mhz):
        """Tune to mhz. True on success."""
        if not self.BAND_BOTTOM_MHZ <= mhz <= self.BAND_TOP_MHZ:   
            print('Frequency out of band 87.5-108 MHz')
            return False

        chan = round((mhz - self.BAND_BOTTOM_MHZ) / self.SPACING_MHZ)   

        # CHANNEL (03h): [15] TUNE, [9:0] CHAN
        self._read_regs()
        self.regs[self.CHANNEL] = (1 << 15) | chan     # TUNE = 1 -> start       
        self._show('CHANNEL', self.regs[self.CHANNEL])
        self._write_regs()

        ok = self._wait_stc()                          # STC = 1                 

        self._read_regs()
        self.regs[self.CHANNEL] &= 0b0111_1111_1111_1111   # TUNE = 0 
        self._write_regs()
        self._wait_stc_clear()                         # STC = 0                 

        self.rds.reset()                               # new station
        if not ok:
            print('Tuning to {:.1f} MHz failed.'.format(mhz))
        return ok

    # =================================================================
    #  Seek - the chip steps channel by channel and stops on the first
    #  one with RSSI >= SEEKTH, SNR >= SKSNR and impulses <= SKCNT.
    #  It stays tuned there.
    #  POWERCFG (02h) bits 10..8:  SKMODE SEEKUP SEEK
    #    up + wrap   -> 0 1 1      down + stop -> 1 0 1
    #  Result in STATUSRSSI (0Ah) bit 13 SF/BL:
    #    0 = station found
    #    1 = nothing found: wrap -> back on the start frequency,
    #                       stop -> left at the band edge
    #  Seek does not update CHANNEL (03h); the tuned channel is in READCHAN (0Bh).
    # =================================================================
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
        found = ok and not (self.regs[self.STATUSRSSI] & (1 << 13))   # valid only if seek finished
        freq  = self._chan_to_mhz(self.regs[self.READCHAN] & 0b11_1111_1111)   # seek updates READCHAN only; [9:0]
        rssi  = self.regs[self.STATUSRSSI] & 0xFF       # [7:0] signal strength

        self.regs[self.POWERCFG] &= ~(1 << 8)          # SEEK = 0               
        self._write_regs()
        self._wait_stc_clear()                         # STC = 0                 
        self.rds.reset()                               # new station

        if found:
            print('Station: {:.1f} MHz  RSSI {} dBuV'.format(freq, rssi))
        elif ok:
            print('Nothing found (SF/BL = 1), at {:.1f} MHz'.format(freq))
        else:
            print('Seek failed, at {:.1f} MHz'.format(freq))
        return found, freq, rssi                       

    # =================================================================
    #  Volume, mute, status
    # =================================================================
    def set_volume(self, vol):
        """Volume 0..15 (0 = silent)."""
        vol = max(0, min(15, vol))                     # keep within bits 3:0, else BAND/SPACE get overwritten
        self._read_regs()
        self.regs[self.SYSCONFIG2] &= 0b1111_1111_1111_0000   # clear VOLUME [3:0]
        self.regs[self.SYSCONFIG2] |= vol                     # insert new volume
        self._write_regs()

    def set_mute(self, muted):
        """POWERCFG bit 14 DMUTE: 0 = muted, 1 = sound on (inverted)."""
        self._read_regs()
        if muted:
            self.regs[self.POWERCFG] &= ~(1 << 14)     # DMUTE = 0 -> muted
        else:
            self.regs[self.POWERCFG] |= 1 << 14        # DMUTE = 1 -> sound on
        self._write_regs()

    def get_frequency(self):
        """Tuned frequency in MHz (READCHAN, valid after seek too)."""
        self._read_regs()
        return self._chan_to_mhz(self.regs[self.READCHAN] & 0b11_1111_1111)   # READCHAN [9:0]

    def get_rssi(self):
        """Signal strength in dBuV (STATUSRSSI bits 7:0)."""
        self._read_regs()
        return self.regs[self.STATUSRSSI] & 0xFF       # low byte = RSSI

    # STATUSRSSI (0Ah):
    #   bit 15 RDSR   new RDS group ready
    #   bit 14 STC    seek/tune complete
    #   bit 13 SF/BL  seek fail / band limit
    #   bit 8  ST     stereo
    #   bits 7:0 RSSI signal strength in dBuV
    def status(self):
        """Print and return (freq_mhz, rssi, stereo)."""
        self._read_regs()
        s = self.regs[self.STATUSRSSI]                 # [8] stereo, [7:0] RSSI
        freq = self._chan_to_mhz(self.regs[self.READCHAN] & 0b11_1111_1111)
        rssi = s & 0xFF
        stereo = bool(s & (1 << 8))                    # 0 / 256 -> False / True
        print('Frequency: {:.1f} MHz  RSSI: {} dBuV  Stereo: {}'.format(
            freq, rssi, 'yes' if stereo else 'no'))
        self._show('STATUSRSSI', s)
        return freq, rssi, stereo

    # =================================================================
    #  link between the chip and the decoder
    # =================================================================
    def rds_update(self):
        """Pass a new RDS group to self.rds if RDSR = 1. Call every ~20 ms.
        True when the station name changed."""
        self._read_regs()
        if not self.regs[self.STATUSRSSI] & (1 << 15):  # RDSR = 0 -> nothing new
            return False
        return self.rds.decode(self.regs[self.RDSB], self.regs[self.RDSC], self.regs[self.RDSD])   # blocks B, C, D
