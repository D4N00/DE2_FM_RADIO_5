# =====================================================================
#  si4703.py – ovládač FM prijímača Si4703 pre MicroPython (trieda Si4703)
#
#  Rozhranie:      2-wire (I2C), adresa 0x10
#  Výber zbernice: Busmode Select Method 1
#                  (SEN = 1, SDIO = 0, GPIO3 = 0 pri nábežnej hrane RST)
#  Hodiny:         interný oscilátor + kryštál 32,768 kHz (XOSCEN = 1)
#  Podľa:          Si4702/03-C19 datasheet (kap. 4.9) a AN230 (kap. 2.1, 3.2)
#
#  Zapojenie (Raspberry Pi Pico, predvolené piny):
#     modul 3.3V  -> Pico 3V3(OUT)  (fyzický pin 36)
#     modul GND   -> Pico GND
#     modul SDIO  -> GP4  (I2C0 SDA)
#     modul SCLK  -> GP5  (I2C0 SCL)
#     modul RST   -> GP6
#     modul GPIO2 -> GP7  (prerušenie STC – "ladenie hotové")
#     modul SEN   -> 3.3V (ak je vyvedený; na väčšine modulov je už na doske HIGH)
#
#  Triedy:
#     Rds     – dekodér RDS (názov stanice, radiotext, PTY, čas)
#     Si4703  – ovládač čipu; objekt Rds má v atribúte radio.rds
#
#  Použitie:
#     from si4703 import Si4703
#     radio = Si4703(sda=4, scl=5, rst=2, int_pin=3)
#     if radio.begin():
#         radio.set_volume(5)
#         radio.set_frequency(97.3)
#         radio.rds_update()          # volaj priebežne (~každých 20 ms)
#         print(radio.rds.ps_name)
# =====================================================================

from machine import Pin, I2C
import time


# =====================================================================
#  RDS dekodér
#  Dáta prichádzajú po skupinách (bloky A, B, C, D = registre 0Ch..0Fh),
#  nová skupina cca každých 87,6 ms; RDSR (0Ah bit 15) = skupina pripravená.
#    Blok B: [15:12] typ skupiny  [11] verzia A/B  [9:5] PTY
#    0A/0B  názov stanice (PS), 4 segmenty po 2 znaky v bloku D
#    2A     radiotext, 16 segmentov po 4 znaky v C + D
#    2B     radiotext, 16 segmentov po 2 znaky v D
#    4A     čas (CT)
# =====================================================================
class Rds:
    # RDS (Europe) programme type names
    PTY_NAMES = (
        "---", "NEWS", "AFFAIRS", "INFO", "SPORT", "EDUCATE", "DRAMA", "CULTURE",
        "SCIENCE", "VARIED", "POP", "ROCK", "EASY", "LIGHT", "CLASSICS", "OTHER M",
        "WEATHER", "FINANCE", "CHILDREN", "SOCIAL", "RELIGION", "PHONE IN", "TRAVEL",
        "LEISURE", "JAZZ", "COUNTRY", "NATION M", "OLDIES", "FOLK M", "DOCUMENT",
        "TEST", "ALARM",
    )

    def __init__(self):
        self.ps_chars = bytearray(b"        ")
        self.rt_chars = bytearray(b" " * 64)   # radiotext (group 2), up to 64 characters
        self.version = 0     # incremented on every change, screens redraw on it
        self.reset()

    def reset(self):
        """Call after retuning: the old station data is no longer valid."""
        self.ps_chars[:] = b"        "
        self._ps_segments = 0    # bit n = segment n received
        self.ps_name = ""        # station name, set once all 8 characters arrived
        self.rt_chars[:] = b" " * 64
        self._rt_ab = -1         # text A/B flag: when it flips, the station sends a new text
        self.pty = 0             # programme type (index into PTY_NAMES)
        self.ct = ""             # clock time from group 4A, "HH:MM" local time
        self._last_group = None  # last processed (B, C, D) – the same group is not decoded twice
        self.version += 1

    def pty_name(self):
        return self.PTY_NAMES[self.pty]

    def rt_text(self):
        """Radiotext as a string, cut at the 0x0D end marker."""
        end = self.rt_chars.find(b"\r")
        raw = self.rt_chars if end < 0 else self.rt_chars[:end]
        return "".join(chr(c) if 32 <= c < 127 else " " for c in raw).strip()

    def decode(self, b, c, d):
        """Processes one RDS group (blocks B, C, D).
        Returns True when the station name changed."""
        group = (b, c, d)
        if group == self._last_group:     # RDSR stays high >= 40 ms -> same group read again
            return False
        self._last_group = group

        if (b >> 5) & 0x1F != self.pty:   # B[9:5] PTY is in every group
            self.pty = (b >> 5) & 0x1F
            self.version += 1

        if b >> 12 == 0:                  # group 0 -> station name
            return self._decode_ps(b, d)
        self._decode_other(b, c, d)
        return False

    def _decode_ps(self, b, d):
        seg = b & 0b11                    # B[1:0] segment 0..3 -> characters 0,2,4,6
        self.ps_chars[seg * 2] = d >> 8
        self.ps_chars[seg * 2 + 1] = d & 0xFF
        self._ps_segments |= 1 << seg
        if self._ps_segments != 0b1111:   # show the name only once all 8 characters arrived
            return False
        name = "".join(chr(c) if 32 <= c < 127 else " " for c in self.ps_chars).strip()
        if name == self.ps_name:
            return False
        self.ps_name = name
        self.version += 1
        return True

    def _decode_other(self, b, c, d):
        """Decodes radiotext (group 2) and clock time (group 4A)."""
        group = b >> 12
        version_b = b & (1 << 11)
        if group == 2:
            ab = (b >> 4) & 1
            if ab != self._rt_ab:
                self._rt_ab = ab
                self.rt_chars[:] = b" " * 64
            seg = b & 0x0F
            if version_b:  # 2B: 2 characters per group in block D
                self.rt_chars[seg * 2] = d >> 8
                self.rt_chars[seg * 2 + 1] = d & 0xFF
            else:  # 2A: 4 characters per group in blocks C and D
                self.rt_chars[seg * 4] = c >> 8
                self.rt_chars[seg * 4 + 1] = c & 0xFF
                self.rt_chars[seg * 4 + 2] = d >> 8
                self.rt_chars[seg * 4 + 3] = d & 0xFF
            self.version += 1
        elif group == 4 and not version_b:
            utc = (((c & 1) << 4) | (d >> 12)) * 60 + ((d >> 6) & 0x3F)
            offset = (d & 0x1F) * 30  # local offset in half hours
            local = (utc - offset if d & 0x20 else utc + offset) % 1440
            new = "{:02d}:{:02d}".format(local // 60, local % 60)
            if new != self.ct:
                self.ct = new
                self.version += 1


class Si4703:
    # -----------------------------------------------------------------
    #  Atribúty triedy – konštanty spoločné pre všetky objekty
    # -----------------------------------------------------------------
    ADDR = 0x10              # pevná 7-bitová adresa Si4703 (0010000b)

    # mená registrov (index v tieňovej kópii self.regs)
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

    # pásmo pre BAND = 00 a SPACE = 01 (Európa)
    BAND_BOTTOM_MHZ = 87.5
    BAND_TOP_MHZ    = 108.0
    SPACING_MHZ     = 0.1

    # -----------------------------------------------------------------
    #  Konštruktor – len uloží nastavenia, s čipom zatiaľ nekomunikuje.
    #  Reset a zapnutie robí begin().
    # -----------------------------------------------------------------
    def __init__(self, sda=4, scl=5, rst=6, int_pin=7, i2c_id=0, debug=True):
        self.sda_pin = sda
        self.scl_pin = scl
        self.rst_pin = rst
        self.i2c_id = i2c_id
        self.debug = debug       # True = vypisuj registre (show)

        # GPIO2 modulu (prerušenie STC); None = čakanie cez I2C (polling)
        self.int_pin = Pin(int_pin, Pin.IN, Pin.PULL_UP) if int_pin is not None else None

        self.i2c = None          # vznikne až v hw_reset() – po výbere zbernice

        # Tieňová kópia registrov
        # Si4703 má 16 registrov po 16 bitoch (00h..0Fh). Nedá sa čítať ani
        # zapisovať jeden konkrétny register – čip vždy:
        #   * pri ČÍTANÍ začne od 0Ah, ide po 0Fh a potom pokračuje 00h..09h
        #   * pri ZÁPISE začne od 02h a ide ďalej (02h, 03h, ... 07h)
        # Preto si držíme v RAM kópiu všetkých 16 registrov, meníme ju
        # a celú ju posielame späť (read-modify-write).
        self.regs = [0] * 16

        self.rds = Rds()         # RDS dáta aktuálnej stanice

    # =================================================================
    #  Pomocné metódy
    # =================================================================
    @staticmethod
    def show(name, value):
        """Vypíše register binárne po štvoriciach bitov: 15..12 11..8 7..4 3..0"""
        b = '{:016b}'.format(value)
        print('{:<11} 0x{:04X}  {} {} {} {}'.format(name, value, b[0:4], b[4:8], b[8:12], b[12:16]))

    def _show(self, name, value):
        """Ako show(), ale len keď je zapnutý debug."""
        if self.debug:
            Si4703.show(name, value)

    def _chan_to_mhz(self, chan):
        """Číslo kanála -> MHz (f = 87,5 + CHAN × 0,1)."""
        return self.BAND_BOTTOM_MHZ + chan * self.SPACING_MHZ

    def _read_regs(self):
        """Prečíta všetkých 16 registrov (32 bajtov) do tieňovej kópie."""
        data = self.i2c.readfrom(self.ADDR, 32)
        # prvé 2 bajty sú register 0Ah, ďalšie 0Bh, ..., potom 0Fh, 00h, 01h, ...
        for i in range(16):
            reg = (0x0A + i) % 16                               # 0A,0B,...,0F,00,01,...,09
            self.regs[reg] = (data[2 * i] << 8) | data[2 * i + 1]   # horný bajt prvý

    def _write_regs(self):
        """Zapíše registre 02h..07h (6 registrov = 12 bajtov).
        08h a 09h sú rezervované a 0Ah..0Fh sú len na čítanie, tie neposielame."""
        buf = bytearray(12)
        for i in range(6):
            value = self.regs[self.POWERCFG + i]
            buf[2 * i]     = value >> 8        # horný bajt
            buf[2 * i + 1] = value & 0xFF      # dolný bajt
        self.i2c.writeto(self.ADDR, buf)

    # =================================================================
    #  KROK 1 – hardvérový reset a výber zbernice (Busmode Method 1)
    # =================================================================
    def hw_reset(self):
        # 1a) RST = 0 -> čip je v resete, jeho zbernica je VYPNUTÁ a nič nepočúva.
        #     Zároveň sa registre vrátia na predvolené hodnoty (aj RDSD = 0,
        #     čím je splnená errata Si4703-C19 "Solution 1").
        rst = Pin(self.rst_pin, Pin.OUT, value=0)

        # 1b) SCLK = 1. Datasheet: pri 2-wire musí byť SCLK HIGH počas
        #     nábežnej hrany RST a ostať HIGH až do prvého I2C STARTu.
        Pin(self.scl_pin, Pin.OUT, value=1)

        # 1c) SDIO = 0. Tu dočasne berieme pin SDA ako obyčajný GPIO výstup.
        #     Pokles SDIO pri SCLK=1 je formálne I2C START, ale čip je v resete,
        #     takže ho ignoruje.
        Pin(self.sda_pin, Pin.OUT, value=0)

        # 1d) Čakáme. RST musí byť LOW aspoň 100 µs (GPIO3 nikto nedrží,
        #     interný 1 MΩ pulldown ho musí stihnúť vybiť na 0) a medzi poklesom
        #     SDIO a hranou RST musí byť > 300 ns. 1 ms je s rezervou.
        time.sleep_ms(1)

        # 1e) RST = 1  <-- TOTO je ten okamih. Čip si teraz prečíta:
        #        GPIO3 = 0  -> Busmode Select Method 1
        #        SDIO  = 0  -> (patrí k metóde 1)
        #        SEN   = 1  -> 2-wire (I2C)
        rst.value(1)

        # 1f) Hold čas (min. 30 ns) – 1 ms s rezervou.
        time.sleep_ms(1)

        # 1g) Vrátime piny do I2C režimu. Vytvorenie objektu I2C prepne piny
        #     späť na hardvérové I2C, SDIO sa uvoľní a pull-up ho vytiahne na 1.
        #     (Nábeh SDIO pri SCLK=1 vyzerá ako STOP – to čipu neprekáža.)
        #     Prvý skutočný START príde až s prvou transakciou.
        self.i2c = I2C(self.i2c_id, sda=Pin(self.sda_pin), scl=Pin(self.scl_pin), freq=100_000)

    def is_connected(self):
        """True, ak čip odpovedá na adrese 0x10."""
        found = self.i2c.scan()
        print('I2C zariadenia:', [hex(a) for a in found])
        return self.ADDR in found

    # =================================================================
    #  KROK 2 + 3 – zapnutie kryštálového oscilátora a zapnutie čipu
    # =================================================================
    def power_up(self):
        # 2a) Načítame registre (čip je teraz v stave "powerdown", ale registre
        #     sa dajú čítať aj zapisovať).
        self._read_regs()
        self._show('DEVICEID', self.regs[self.DEVICEID])
        self._show('CHIPID', self.regs[self.CHIPID])

        # 2b) TEST1 (07h) – zapnutie kryštálového oscilátora.
        #     bit 15    XOSCEN = 1  -> zapni interný oscilátor s kryštálom
        #     bit 14    AHIZEN = 0
        #     bity 13:0 musia byť v powerdown 0x0100 (rezervované, AN230 3.2.2)
        #
        #                           XOSCEN
        #                           |AHIZEN
        #                           ||  rezervované = 0x0100
        self.regs[self.TEST1] =   0b1000_0001_0000_0000      # = 0x8100
        self._write_regs()        # posiela 02h..07h; 02h..06h ostávajú, ako sme ich prečítali

        # 2c) Kryštál sa musí rozkmitať: aspoň 500 ms PRED nastavením ENABLE.
        time.sleep_ms(500)

        # 3a) Znova načítame registre (čip mohol niečo zmeniť) a nastavíme konfiguráciu.
        self._read_regs()

        # SYSCONFIG1 (04h)
        #   bit 15    RDSIEN  = 0   prerušenie pri RDS dátach – nechceme
        #   bit 14    STCIEN  = 1   prerušenie na GPIO2, keď je ladenie/seek hotové
        #   bit 13    -       = 0
        #   bit 12    RDS     = 1   zapni RDS (názov stanice, text)
        #   bit 11    DE      = 1   deemfáza 50 µs (Európa); 0 = 75 µs (USA)
        #   bit 10    AGCD    = 0   AGC zapnuté
        #   bity 9:8  -       = 00
        #   bity 7:6  BLNDADJ = 00  prah stereo/mono – predvolený
        #   bity 5:4  GPIO3   = 00  (pri XOSCEN=1 sa ignoruje, GPIO3 patrí kryštálu)
        #   bity 3:2  GPIO2   = 01  GPIO2 = výstup prerušenia (STC)
        #   bity 1:0  GPIO1   = 00  nepoužité
        #
        #                             RDSIEN,STCIEN,-,RDS | DE,AGCD,-,- | BLNDADJ,GPIO3 | GPIO2,GPIO1
        self.regs[self.SYSCONFIG1] = 0b0101_1000_0000_0100      # = 0x5804

        # SYSCONFIG2 (05h)
        #   bity 15:8 SEEKTH = 0001_1001 (25)  prah RSSI pre seek (odporúčané v AN230/AN284)
        #   bity 7:6  BAND   = 00   87,5–108 MHz (Európa/USA)
        #   bity 5:4  SPACE  = 01   rozostup kanálov 100 kHz (Európa); 00 = 200 kHz (USA)
        #   bity 3:0  VOLUME = 0001 hlasitosť 1 z 15 (0 = stlmené)
        #
        #                             SEEKTH ...........  BAND,SPACE  VOLUME
        self.regs[self.SYSCONFIG2] = 0b0001_1001_0001_0001      # = 0x1911

        # SYSCONFIG3 (06h)
        #   bity 15:14 SMUTER = 00, bity 13:12 SMUTEA = 00 (softmute – predvolené)
        #   bity 11:9  -      = 000
        #   bit 8      VOLEXT = 0   (1 = hlasitosť o 30 dB tichšia, jemnejší rozsah)
        #   bity 7:4   SKSNR  = 0100  min. SNR pre seek
        #   bity 3:0   SKCNT  = 1000  max. počet FM impulzov pre seek
        #
        #                             SMUTER,SMUTEA,-,- | -,-,-,VOLEXT | SKSNR | SKCNT
        self.regs[self.SYSCONFIG3] = 0b0000_0000_0100_1000      # = 0x0048

        # 3b) POWERCFG (02h) – samotné zapnutie čipu
        #   bit 15    DSMUTE  = 0   softmute zapnutý (tlmí šum pri slabom signáli)
        #   bit 14    DMUTE   = 1   1 = ZRUŠ stlmenie (pozor, je to obrátené!)
        #   bit 13    MONO    = 0   stereo povolené
        #   bit 12    -       = 0
        #   bit 11    RDSM    = 0   RDS standard mode
        #   bit 10    SKMODE  = 0   seek na konci pásma pokračuje od začiatku
        #   bit 9     SEEKUP  = 0
        #   bit 8     SEEK    = 0   teraz nehľadáme
        #   bit 7     -       = 0
        #   bit 6     DISABLE = 0   } ENABLE=1 + DISABLE=0 = ZAPNI
        #   bity 5:1  -       = 0   }
        #   bit 0     ENABLE  = 1   }
        #
        #                           DSMUTE,DMUTE,MONO,- | RDSM,SKMODE,SEEKUP,SEEK | -,DISABLE,-,- | -,-,-,ENABLE
        self.regs[self.POWERCFG] = 0b0100_0000_0000_0001      # = 0x4001

        self._write_regs()       # pošle 02h..07h naraz – konfiguráciu aj ENABLE

        # 3c) Čakanie na nábeh čipu (Powerup Time v datasheete, max. ~110 ms).
        time.sleep_ms(110)

        # 3d) Odteraz VŽDY najprv _read_regs(), až potom zápis!
        #     Po zapnutí čip sám zmení TEST1 bity 13:0 na 0x3C04 a tie sa
        #     musia zachovať. Keby sme poslali staré 0x8100, rozbijeme to.
        self._read_regs()
        if self.debug:
            print('Po zapnutí:')
        for name, r in (('POWERCFG', self.POWERCFG), ('SYSCONFIG1', self.SYSCONFIG1),
                        ('SYSCONFIG2', self.SYSCONFIG2), ('TEST1', self.TEST1)):
            self._show(name, self.regs[r])

    def begin(self):
        """Reset + kontrola spojenia + zapnutie. Vracia True, ak je čip pripravený."""
        self.hw_reset()                      # KROK 1: reset + výber I2C
        if not self.is_connected():
            print('Si4703 sa neozval na 0x10 – skontroluj zapojenie, napájanie, pull-upy, SEN=1 a RST.')
            return False
        self.power_up()                      # KROK 2 + 3: oscilátor + ENABLE
        return True

    # =================================================================
    #  Čakanie na STC (Seek/Tune Complete)
    # =================================================================
    def _wait_stc(self, timeout_ms=3000):
        """Počká, kým je ladenie/seek hotové. Vracia True, ak čip nastavil STC.
        S int_pin: čakáme, kým čip stiahne GPIO2 na 0 (impulz ~5 ms) – I2C je
        počas ladenia v kľude (errata kryštálu: aktivita na SDIO spôsobuje jitter).
        Bez int_pin: pýtame sa po I2C (polling) – funguje, ale môže zhoršiť ladenie."""
        start = time.ticks_ms()
        if self.int_pin is not None:
            while self.int_pin.value() == 1:
                if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                    break
            else:
                return True                       # impulz na GPIO2 prišiel
            # Timeout: zistíme cez I2C, čo sa stalo
            self._read_regs()
            if self.regs[self.STATUSRSSI] & (1 << 14):
                print('Timeout: STC = 1, ale na GPIO2 neprišiel impulz -> skontroluj vodič GPIO2.')
                return True
            print('Timeout: čip ladenie/seek nedokončil (STC = 0).')
            return False
        while True:
            time.sleep_ms(40)
            self._read_regs()
            if self.regs[self.STATUSRSSI] & (1 << 14):      # bit 14 = STC
                return True
            if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                print('Timeout: čip ladenie/seek nedokončil (STC = 0).')
                return False

    def _wait_stc_clear(self, timeout_ms=1000):
        """Po vynulovaní TUNE/SEEK počká, kým čip zhodí STC späť na 0."""
        start = time.ticks_ms()
        while True:
            self._read_regs()
            if not self.regs[self.STATUSRSSI] & (1 << 14):
                return True
            if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                print('Timeout pri nulovaní STC')
                return False

    # =================================================================
    #  Ladenie na frekvenciu
    # =================================================================
    def set_frequency(self, mhz):
        """Naladí frekvenciu v MHz. Vracia True pri úspechu."""
        if not self.BAND_BOTTOM_MHZ <= mhz <= self.BAND_TOP_MHZ:
            print('Frekvencia mimo pásma 87,5–108 MHz')
            return False

        # Pre BAND=00 a SPACE=100 kHz:  f = 87,5 MHz + CHAN × 0,1 MHz
        chan = round((mhz - self.BAND_BOTTOM_MHZ) / self.SPACING_MHZ)   # napr. 97,3 MHz -> 98

        # CHANNEL (03h)
        #   bit 15    TUNE = 1   spusti ladenie
        #   bity 14:10 -   = 0
        #   bity 9:0  CHAN = číslo kanála
        #     napr. 98 = 0b00_0110_0010  ->  0b1000_0000_0110_0010
        self._read_regs()
        self.regs[self.CHANNEL] = (1 << 15) | chan
        self._show('CHANNEL', self.regs[self.CHANNEL])
        self._write_regs()

        ok = self._wait_stc()

        # Po STC musíme TUNE vynulovať (bit 15 -> 0), inak čip nevynuluje STC
        # a ďalšie ladenie sa nespustí.
        self._read_regs()
        self.regs[self.CHANNEL] &= 0b0111_1111_1111_1111
        self._write_regs()

        # Počkáme, kým čip zhodí STC späť na 0.
        self._wait_stc_clear()

        self.rds.reset()         # nová stanica -> staré RDS dáta neplatia
        if not ok:
            print('Ladenie na {:.1f} MHz zlyhalo.'.format(mhz))
        return ok

    # =================================================================
    #  Seek – automatické hľadanie stanice
    # =================================================================
    def seek(self, up=True, wrap=True):
        """Nájde najbližšiu stanicu od aktuálnej frekvencie.
        up   = True  -> hľadaj nahor (doprava),  False -> nadol (doľava)
        wrap = True  -> na konci pásma pokračuj z druhého konca (SKMODE = 0)
               False -> na konci pásma zastav                  (SKMODE = 1)
        Vracia (nájdené, frekvencia_MHz, rssi)."""

        # 1) Nastavenie bitov v POWERCFG (02h)
        #    bit 10 SKMODE : 0 = wrap (pokračuj dookola), 1 = zastav na konci pásma
        #    bit  9 SEEKUP : 1 = nahor, 0 = nadol
        #    bit  8 SEEK   : 1 = štart
        #
        #    bity 10..8:  SKMODE SEEKUP SEEK
        #    napr. nahor + wrap      -> 0 1 1  (xxxx x011 xxxx xxxx)
        #          nadol + stop      -> 1 0 1  (xxxx x101 xxxx xxxx)
        self._read_regs()
        if wrap:
            self.regs[self.POWERCFG] &= ~(1 << 10)     # SKMODE = 0
        else:
            self.regs[self.POWERCFG] |= (1 << 10)      # SKMODE = 1
        if up:
            self.regs[self.POWERCFG] |= (1 << 9)       # SEEKUP = 1
        else:
            self.regs[self.POWERCFG] &= ~(1 << 9)      # SEEKUP = 0
        self.regs[self.POWERCFG] |= (1 << 8)           # SEEK = 1 -> štart
        self._show('POWERCFG', self.regs[self.POWERCFG])
        self._write_regs()

        # 2) Čakanie na koniec. Prechod celým pásmom (205 kanálov) môže trvať
        #    aj ~12 s, preto dlhší timeout. Počas seeku nepollujeme I2C (errata).
        ok = self._wait_stc(timeout_ms=15000)

        # 3) Výsledok. SF/BL (0Ah, bit 13):
        #    0 = našiel platnú stanicu
        #    1 = wrap:  nič nenašiel, čip sa VRÁTIL na pôvodnú frekvenciu
        #        stop:  narazil na koniec pásma a ostal tam
        #    Bez STC výsledok neplatí (seek nedobehol) -> berieme ako neúspech.
        self._read_regs()
        found = ok and not (self.regs[self.STATUSRSSI] & (1 << 13))
        freq  = self._chan_to_mhz(self.regs[self.READCHAN] & 0b11_1111_1111)
        rssi  = self.regs[self.STATUSRSSI] & 0xFF

        # 4) Ukončenie handshaku: SEEK = 0, potom počkať, kým čip zhodí STC
        #    (tým sa vynuluje aj SF/BL).
        self.regs[self.POWERCFG] &= ~(1 << 8)          # SEEK = 0
        self._write_regs()
        self._wait_stc_clear()
        self.rds.reset()

        if found:
            print('Stanica: {:.1f} MHz  RSSI {} dBµV'.format(freq, rssi))
        elif ok:
            print('Nič nenájdené (SF/BL = 1), frekvencia ostala {:.1f} MHz'.format(freq))
        else:
            print('Seek zlyhal, frekvencia {:.1f} MHz'.format(freq))
        return found, freq, rssi

    # =================================================================
    #  Hlasitosť a stav
    # =================================================================
    def set_volume(self, vol):
        """Hlasitosť 0–15 (0 = stlmené)."""
        vol = max(0, min(15, vol))
        self._read_regs()
        self.regs[self.SYSCONFIG2] &= 0b1111_1111_1111_0000   # vynuluj bity 3:0 (VOLUME)
        self.regs[self.SYSCONFIG2] |= vol                     # a vlož novú hlasitosť
        self._write_regs()

    def get_frequency(self):
        """Aktuálne naladená frekvencia v MHz (z READCHAN – platí aj po seeku)."""
        self._read_regs()
        return self._chan_to_mhz(self.regs[self.READCHAN] & 0b11_1111_1111)

    def status(self):
        """Vypíše frekvenciu, RSSI a stereo. Vracia (MHz, rssi, stereo)."""
        self._read_regs()
        s = self.regs[self.STATUSRSSI]
        # STATUSRSSI (0Ah): bit 14 STC, bit 13 SF/BL, bit 8 ST (stereo), bity 7:0 RSSI
        freq = self._chan_to_mhz(self.regs[self.READCHAN] & 0b11_1111_1111)
        rssi = s & 0xFF
        stereo = bool(s & (1 << 8))
        print('Frekvencia: {:.1f} MHz  RSSI: {} dBµV  Stereo: {}'.format(
            freq, rssi, 'áno' if stereo else 'nie'))
        self._show('STATUSRSSI', s)
        return freq, rssi, stereo

    def get_rssi(self):
        """Sila signálu v dBµV (STATUSRSSI bity 7:0)."""
        self._read_regs()
        return self.regs[self.STATUSRSSI] & 0xFF

    def set_mute(self, muted):
        """POWERCFG bit 14 DMUTE: 0 = stlmené, 1 = zvuk zapnutý (obrátene!)."""
        self._read_regs()
        if muted:
            self.regs[self.POWERCFG] &= ~(1 << 14)
        else:
            self.regs[self.POWERCFG] |= 1 << 14
        self._write_regs()

    # =================================================================
    #  RDS
    # =================================================================
    def rds_update(self):
        """Prečíta jednu RDS skupinu, ak je pripravená (RDSR = 1), a pošle ju
        dekodéru self.rds. Volaj priebežne (~každých 20 ms).
        Vracia True, keď sa zmenil názov stanice."""
        self._read_regs()
        if not self.regs[self.STATUSRSSI] & (1 << 15):   # bit 15 = RDSR
            return False
        return self.rds.decode(self.regs[self.RDSB], self.regs[self.RDSC], self.regs[self.RDSD])
