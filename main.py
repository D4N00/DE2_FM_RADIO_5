import json
import time
from array import array

import font_5x7
import font_profont12
import font_profont29
import u8text
from gpio_devices import Button
from machine import I2C, Pin
from rotary import Rotary  # Rotary.RANGE_BOUNDED / RANGE_WRAP / RANGE_UNBOUNDED
from rotary_irq_rp2 import RotaryIRQ  # rotary encoder (works on Pico and ESP32)
from sh1106 import SH1106, SH1106_I2C

# Encoder pins: CLK = GP14, DT = GP13, SW = GP12 (if it counts the wrong way, swap CLK and DT)
ENC_CLK = 14
ENC_DT = 13
ENC_SW = 12


# Volume encoder: CLK = GP17, DT = GP16, SW = GP15 (if it counts the wrong way, swap CLK and DT)
ENC2_CLK = 17
ENC2_DT = 16
ENC2_SW = 15

# OLED SH1106 128x64 on I2C0: SDA = GP4, SCL = GP5, address 0x3C
OLED_SDA = 4
OLED_SCL = 5
OLED_ADDR = 0x3C

SDA_PIN = 4
SCL_PIN = 5
RST_PIN = 2
INT_PIN = 3  # GPIO2 modulu; ak ho nezapojíš, daj None

I2C_ID = 0  # GP4/GP5 patria pod I2C0
ADDR = 0x10  # pevná 7-bitová adresa Si4703 (0010000b)

# ---------------------------------------------------------------------
#  Tieňová kópia registrov
#  Si4703 má 16 registrov po 16 bitoch (00h..0Fh). Nedá sa čítať ani
#  zapisovať jeden konkrétny register – čip vždy:
#    * pri ČÍTANÍ začne od 0Ah, ide po 0Fh a potom pokračuje 00h..09h
#    * pri ZÁPISE začne od 02h a ide ďalej (02h, 03h, ... 07h)
#  Preto si držíme v RAM kópiu všetkých 16 registrov, meníme ju
#  a celú ju posielame späť (read-modify-write).
# ---------------------------------------------------------------------
regs = [0] * 16

# mená registrov (len pre čitateľnosť)
DEVICEID = 0x00
CHIPID = 0x01
POWERCFG = 0x02
CHANNEL = 0x03
SYSCONFIG1 = 0x04
SYSCONFIG2 = 0x05
SYSCONFIG3 = 0x06
TEST1 = 0x07
STATUSRSSI = 0x0A
READCHAN = 0x0B
RDSB = 0x0D
RDSC = 0x0E
RDSD = 0x0F


def show(name, value):
    """Vypíše register binárne po štvoriciach bitov: 15..12 11..8 7..4 3..0"""
    b = "{:016b}".format(value)
    print(
        "{:<11} 0x{:04X}  {} {} {} {}".format(
            name, value, b[0:4], b[4:8], b[8:12], b[12:16]
        )
    )


def read_regs(i2c):
    """Prečíta všetkých 16 registrov (32 bajtov) do tieňovej kópie."""
    data = i2c.readfrom(ADDR, 32)
    for i in range(16):
        reg = (0x0A + i) % 16
        regs[reg] = (data[2 * i] << 8) | data[2 * i + 1]  # horný bajt prvý


def write_regs(i2c):
    """Zapíše registre 02h..07h (6 registrov = 12 bajtov).
    08h a 09h sú rezervované a 0Ah..0Fh sú len na čítanie, tie neposielame."""
    buf = bytearray(12)
    for i in range(6):
        value = regs[POWERCFG + i]
        buf[2 * i] = value >> 8  # horný bajt
        buf[2 * i + 1] = value & 0xFF  # dolný bajt
    i2c.writeto(ADDR, buf)


def hw_reset():
    # 1a) RST = 0 -> čip je v resete, jeho zbernica je VYPNUTÁ a nič nepočúva.
    #     Zároveň sa registre vrátia na predvolené hodnoty (aj RDSD = 0,
    #     čím je splnená errata Si4703-C19 "Solution 1").
    rst = Pin(RST_PIN, Pin.OUT, value=0)

    # 1b) SCLK = 1. Datasheet: pri 2-wire musí byť SCLK HIGH počas
    #     nábežnej hrany RST a ostať HIGH až do prvého I2C STARTu.
    scl = Pin(SCL_PIN, Pin.OUT, value=1)

    # 1c) SDIO = 0. Tu dočasne berieme pin SDA ako obyčajný GPIO výstup.
    #     Pokles SDIO pri SCLK=1 je formálne I2C START, ale čip je v resete,
    #     takže ho ignoruje.
    sda = Pin(SDA_PIN, Pin.OUT, value=0)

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

    # 1g) Vrátime piny do I2C režimu. Vytvorenie objektu I2C prepne GP4/GP5
    #     späť na hardvérové I2C, SDIO sa uvoľní a pull-up ho vytiahne na 1.
    #     (Nábeh SDIO pri SCLK=1 vyzerá ako STOP – to čipu neprekáža.)
    #     Prvý skutočný START príde až s prvou transakciou nižšie.
    i2c = I2C(I2C_ID, sda=Pin(SDA_PIN), scl=Pin(SCL_PIN), freq=100_000)
    return i2c


def power_up(i2c):
    # 2a) Načítame registre (čip je teraz v stave "powerdown", ale registre
    #     sa dajú čítať aj zapisovať).
    read_regs(i2c)
    show("DEVICEID", regs[DEVICEID])
    show("CHIPID", regs[CHIPID])

    # 2b) TEST1 (07h) – zapnutie kryštálového oscilátora.
    #     bit 15    XOSCEN = 1  -> zapni interný oscilátor s kryštálom
    #     bit 14    AHIZEN = 0
    #     bity 13:0 musia byť v powerdown 0x0100 (rezervované, AN230 3.2.2)
    #
    #                      XOSCEN
    #                      |AHIZEN
    #                      ||  rezervované = 0x0100
    regs[TEST1] = 0b1000_0001_0000_0000  # = 0x8100
    write_regs(i2c)  # posiela 02h..07h; 02h..06h ostávajú, ako sme ich prečítali

    # 2c) Kryštál sa musí rozkmitať: aspoň 500 ms PRED nastavením ENABLE.
    time.sleep_ms(500)

    # 3a) Znova načítame registre (čip mohol niečo zmeniť) a nastavíme konfiguráciu.
    read_regs(i2c)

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
    #                        RDSIEN,STCIEN,-,RDS | DE,AGCD,-,- | BLNDADJ,GPIO3 | GPIO2,GPIO1
    regs[SYSCONFIG1] = 0b0101_1000_0000_0100  # = 0x5804

    # SYSCONFIG2 (05h)
    #   bity 15:8 SEEKTH = 0001_1001 (25)  prah RSSI pre seek (odporúčané v AN230/AN284)
    #   bity 7:6  BAND   = 00   87,5–108 MHz (Európa/USA)
    #   bity 5:4  SPACE  = 01   rozostup kanálov 100 kHz (Európa); 00 = 200 kHz (USA)
    #   bity 3:0  VOLUME = 0001 hlasitosť 1 z 15 (0 = stlmené)
    #
    #                        SEEKTH ...........  BAND,SPACE  VOLUME
    regs[SYSCONFIG2] = 0b0001_1001_0001_0001  # = 0x1911

    # SYSCONFIG3 (06h)
    #   bity 15:14 SMUTER = 00, bity 13:12 SMUTEA = 00 (softmute – predvolené)
    #   bity 11:9  -      = 000
    #   bit 8      VOLEXT = 0   (1 = hlasitosť o 30 dB tichšia, jemnejší rozsah)
    #   bity 7:4   SKSNR  = 0100  min. SNR pre seek
    #   bity 3:0   SKCNT  = 1000  max. počet FM impulzov pre seek
    #
    #                        SMUTER,SMUTEA,-,- | -,-,-,VOLEXT | SKSNR | SKCNT
    regs[SYSCONFIG3] = 0b0000_0000_0100_1000  # = 0x0048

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
    #                      DSMUTE,DMUTE,MONO,- | RDSM,SKMODE,SEEKUP,SEEK | -,DISABLE,-,- | -,-,-,ENABLE
    regs[POWERCFG] = 0b0100_0000_0000_0001  # = 0x4001

    write_regs(i2c)  # pošle 02h..07h naraz – konfiguráciu aj ENABLE

    # 3c) Čakanie na nábeh čipu (Powerup Time v datasheete, max. ~110 ms).
    time.sleep_ms(110)

    # 3d) Odteraz VŽDY najprv read_regs(), až potom zápis!
    #     Po zapnutí čip sám zmení TEST1 bity 13:0 na 0x3C04 a tie sa
    #     musia zachovať. Keby sme poslali staré 0x8100, rozbijeme to.
    read_regs(i2c)
    print("Po zapnutí:")
    for name, r in (
        ("POWERCFG", POWERCFG),
        ("SYSCONFIG1", SYSCONFIG1),
        ("SYSCONFIG2", SYSCONFIG2),
        ("TEST1", TEST1),
    ):
        show(name, regs[r])


def wait_stc(i2c, int_pin, timeout_ms=3000):
    """Počká, kým je ladenie/seek hotové.
    S int_pin: čakáme, kým čip stiahne GPIO2 na 0 (impulz ~5 ms) – I2C je
    počas ladenia v kľude (errata kryštálu: aktivita na SDIO spôsobuje jitter).
    Bez int_pin: pýtame sa po I2C (polling) – funguje, ale môže zhoršiť ladenie."""
    start = time.ticks_ms()
    if int_pin is not None:
        while int_pin.value() == 1:
            if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
                print("Timeout STC")
                return
        return
    while True:
        time.sleep_ms(40)
        read_regs(i2c)
        if regs[STATUSRSSI] & (1 << 14):  # bit 14 = STC
            return
        if time.ticks_diff(time.ticks_ms(), start) > timeout_ms:
            print("Timeout STC")
            return


# =====================================================================
#  Ladenie na frekvenciu
# =====================================================================
def set_frequency(i2c, mhz, int_pin=None):
    # Pre BAND=00 a SPACE=100 kHz:  f = 87,5 MHz + CHAN × 0,1 MHz
    chan = round((mhz - 87.5) * 10)  # napr. 97,3 MHz -> 98

    # CHANNEL (03h)
    #   bit 15    TUNE = 1   spusti ladenie
    #   bity 14:10 -   = 0
    #   bity 9:0  CHAN = číslo kanála
    #     napr. 98 = 0b00_0110_0010  ->  0b1000_0000_0110_0010
    read_regs(i2c)
    regs[CHANNEL] = (1 << 15) | chan
    show("CHANNEL", regs[CHANNEL])
    write_regs(i2c)

    wait_stc(i2c, int_pin)

    # Po STC musíme TUNE vynulovať (bit 15 -> 0), inak čip nevynuluje STC
    # a ďalšie ladenie sa nespustí.
    read_regs(i2c)
    regs[CHANNEL] &= 0b0111_1111_1111_1111
    write_regs(i2c)

    # Počkáme, kým čip zhodí STC späť na 0.
    while True:
        read_regs(i2c)
        if not regs[STATUSRSSI] & (1 << 14):
            break


def seek(i2c, up=True, wrap=True, int_pin=None):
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
    read_regs(i2c)
    if wrap:
        regs[POWERCFG] &= ~(1 << 10)  # SKMODE = 0
    else:
        regs[POWERCFG] |= 1 << 10  # SKMODE = 1
    if up:
        regs[POWERCFG] |= 1 << 9  # SEEKUP = 1
    else:
        regs[POWERCFG] &= ~(1 << 9)  # SEEKUP = 0
    regs[POWERCFG] |= 1 << 8  # SEEK = 1 -> štart
    show("POWERCFG", regs[POWERCFG])
    write_regs(i2c)

    # 2) Čakanie na koniec. Prechod celým pásmom (205 kanálov) môže trvať
    #    aj ~12 s, preto dlhší timeout. Počas seeku nepollujeme I2C (errata).
    wait_stc(i2c, int_pin, timeout_ms=15000)

    # 3) Výsledok. SF/BL (0Ah, bit 13):
    #    0 = našiel platnú stanicu
    #    1 = wrap:  nič nenašiel, čip sa VRÁTIL na pôvodnú frekvenciu
    #        stop:  narazil na koniec pásma a ostal tam
    read_regs(i2c)
    found = not (regs[STATUSRSSI] & (1 << 13))
    freq = 87.5 + (regs[READCHAN] & 0b11_1111_1111) * 0.1
    rssi = regs[STATUSRSSI] & 0xFF

    # 4) Ukončenie handshaku: SEEK = 0, potom počkať, kým čip zhodí STC
    #    (tým sa vynuluje aj SF/BL).
    regs[POWERCFG] &= ~(1 << 8)  # SEEK = 0
    write_regs(i2c)
    start = time.ticks_ms()
    while True:
        read_regs(i2c)
        if not regs[STATUSRSSI] & (1 << 14):
            break
        if time.ticks_diff(time.ticks_ms(), start) > 1000:
            print("Timeout pri nulovaní STC")
            break

    if found:
        print("Stanica: {:.1f} MHz  RSSI {} dBµV".format(freq, rssi))
    else:
        print("Nič nenájdené (SF/BL = 1), frekvencia ostala {:.1f} MHz".format(freq))
    return found, freq, rssi


def set_volume(i2c, vol):
    vol = max(0, min(15, vol))
    read_regs(i2c)
    regs[SYSCONFIG2] &= 0b1111_1111_1111_0000  # vynuluj bity 3:0 (VOLUME)
    regs[SYSCONFIG2] |= vol  # a vlož novú hlasitosť
    write_regs(i2c)


def status(i2c):
    read_regs(i2c)
    s = regs[STATUSRSSI]
    # STATUSRSSI (0Ah): bit 14 STC, bit 13 SF/BL, bit 8 ST (stereo), bity 7:0 RSSI
    freq = 87.5 + (regs[READCHAN] & 0b11_1111_1111) * 0.1
    print(
        "Frekvencia: {:.1f} MHz  RSSI: {} dBµV  Stereo: {}".format(
            freq, s & 0xFF, "áno" if s & (1 << 8) else "nie"
        )
    )
    show("STATUSRSSI", s)


def get_rssi(i2c):
    """Signal strength in dBµV (STATUSRSSI bits 7:0)."""
    read_regs(i2c)
    return regs[STATUSRSSI] & 0xFF


# RSSI (dBµV) needed for 1, 2, 3, 4 bars; tune to taste
RSSI_LEVELS = (10, 20, 30, 40)


def rssi_bars(rssi):
    return sum(1 for level in RSSI_LEVELS if rssi >= level)


ps_chars = bytearray(b"        ")
ps_segments = 0  # bit n = segment n received
ps_name = ""
rt_chars = bytearray(b" " * 64)  # radiotext (group 2), up to 64 characters
rt_ab = -1  # text A/B flag: when it flips, the station sends a new text
pty = 0  # programme type (index into PTY_NAMES)
ct = ""  # clock time from group 4A, "HH:MM" local time
rds_version = 0  # incremented on every change, the RDS INFO screen redraws on it

# RDS (Europe) programme type names
PTY_NAMES = (
    "---", "NEWS", "AFFAIRS", "INFO", "SPORT", "EDUCATE", "DRAMA", "CULTURE",
    "SCIENCE", "VARIED", "POP", "ROCK", "EASY", "LIGHT", "CLASSICS", "OTHER M",
    "WEATHER", "FINANCE", "CHILDREN", "SOCIAL", "RELIGION", "PHONE IN", "TRAVEL",
    "LEISURE", "JAZZ", "COUNTRY", "NATION M", "OLDIES", "FOLK M", "DOCUMENT",
    "TEST", "ALARM",
)


def rds_reset():
    """Call after retuning: the old station data is no longer valid."""
    global ps_segments, ps_name, rt_ab, pty, ct, rds_version
    ps_chars[:] = b"        "
    ps_segments = 0
    ps_name = ""
    rt_chars[:] = b" " * 64
    rt_ab = -1
    pty = 0
    ct = ""
    rds_version += 1


def rt_text():
    """Radiotext as a string, cut at the 0x0D end marker."""
    end = rt_chars.find(b"\r")
    raw = rt_chars if end < 0 else rt_chars[:end]
    return "".join(chr(c) if 32 <= c < 127 else " " for c in raw).strip()


def rds_other(b, c, d):
    """Decodes PTY, radiotext (group 2) and clock time (group 4A)."""
    global pty, rt_ab, ct, rds_version
    group = b >> 12
    version_b = b & (1 << 11)
    if (b >> 5) & 0x1F != pty:
        pty = (b >> 5) & 0x1F
        rds_version += 1
    if group == 2:
        ab = (b >> 4) & 1
        if ab != rt_ab:
            rt_ab = ab
            rt_chars[:] = b" " * 64
        seg = b & 0x0F
        if version_b:  # 2B: 2 characters per group in block D
            rt_chars[seg * 2] = d >> 8
            rt_chars[seg * 2 + 1] = d & 0xFF
        else:  # 2A: 4 characters per group in blocks C and D
            rt_chars[seg * 4] = c >> 8
            rt_chars[seg * 4 + 1] = c & 0xFF
            rt_chars[seg * 4 + 2] = d >> 8
            rt_chars[seg * 4 + 3] = d & 0xFF
        rds_version += 1
    elif group == 4 and not version_b:
        utc = (((c & 1) << 4) | (d >> 12)) * 60 + ((d >> 6) & 0x3F)
        offset = (d & 0x1F) * 30  # local offset in half hours
        local = (utc - offset if d & 0x20 else utc + offset) % 1440
        new = f"{local // 60:02d}:{local % 60:02d}"
        if new != ct:
            ct = new
            rds_version += 1


def rds_update(i2c):
    """Reads one RDS group if ready. Returns True when the station name changed."""
    global ps_segments, ps_name
    read_regs(i2c)
    if not regs[STATUSRSSI] & (1 << 15):  # bit 15 = RDSR, new group ready
        return False
    b = regs[RDSB]
    d = regs[RDSD]
    if b >> 12 != 0:  # not group 0 -> not the station name
        rds_other(b, regs[RDSC], d)
        return False
    seg = b & 0b11
    ps_chars[seg * 2] = d >> 8
    ps_chars[seg * 2 + 1] = d & 0xFF
    ps_segments |= 1 << seg
    if ps_segments != 0b1111:  # show the name only once all 8 characters arrived
        return False
    name = "".join(chr(c) if 32 <= c < 127 else " " for c in ps_chars).strip()
    if name == ps_name:
        return False
    ps_name = name
    global rds_version
    rds_version += 1
    return True


def set_mute(i2c, muted):
    # POWERCFG bit 14 DMUTE: 0 = muted, 1 = sound on (inverted!)
    read_regs(i2c)
    if muted:
        regs[POWERCFG] &= ~(1 << 14)
    else:
        regs[POWERCFG] |= 1 << 14
    write_regs(i2c)


MUTE_ICON = (
    "...#.......",
    "..##.#...#.",
    "####..#.#..",
    "####...#...",
    "####..#.#..",
    "..##.#...#.",
    "...#.......",
)


def drawMainScreen(
    oled: SH1106,
    freq: float = 87.5,
    volume: int = 4,
    rssi: int = 0,
    rds: str = "",
    muted: bool = False,
    preset: str = "",
):

    oled.fill(0)
    # preset_bg
    if preset:
        oled.fill_rect(0, 0, u8text.width(font_5x7, preset) + 4, 9, 1)
        u8text.text(oled, font_5x7, 2, 7, preset, 2)
    # stereo
    u8text.text(oled, font_5x7, 19, 7, "STEREO")

    # volume
    if muted:
        for y, row in enumerate(MUTE_ICON):
            for x, c in enumerate(row):
                if c == "#":
                    oled.pixel(58 + x, 1 + y, 1)
    else:
        u8text.text(oled, font_5x7, 58, 7, f"VOL {volume}")

    bars = rssi_bars(rssi)
    for i, (x, y, h) in enumerate(((110, 6, 2), (115, 4, 4), (120, 2, 6), (125, 0, 8))):
        if i < bars:
            oled.fill_rect(x, y, 3, h, 1)
        else:
            oled.hline(x, 7, 3, 1)

    # top_sep
    oled.line(0, 11, 127, 11, 1)

    # freq
    u8text.text(oled, font_profont29, 6, 34, f"{freq:.1f}")

    # unit
    u8text.text(oled, font_profont12, 100, 35, "MHz")

    # scale
    oled.line(4, 47, 123, 47, 1)

    # tick_88
    oled.line(7, 44, 7, 47, 1)

    # tick_90
    oled.line(19, 46, 19, 47, 1)

    # tick_92
    oled.line(30, 44, 30, 47, 1)

    # tick_94
    oled.line(42, 46, 42, 47, 1)

    # tick_96
    oled.line(53, 44, 53, 47, 1)

    # tick_98
    oled.line(65, 46, 65, 47, 1)

    # tick_100
    oled.line(77, 44, 77, 47, 1)

    # tick_102
    oled.line(88, 46, 88, 47, 1)

    # tick_104
    oled.line(100, 44, 100, 47, 1)

    # tick_106
    oled.line(111, 46, 111, 47, 1)

    # tick_108
    oled.line(123, 44, 123, 47, 1)
    t = (freq - 87.5) / (108.0 - 87.5)
    x_point = round(4 + t * (123 - 4))
    # marker
    for i in range(4):
        oled.hline(x_point - 3 + i, 39 + i, 7 - 2 * i, 1)
    # rds_bg
    oled.fill_rect(0, 52, 128, 12, 1)

    # rds
    u8text.text(oled, font_5x7, 3, 60, (rds or "---"), 2)

    oled.show()


# menu items from the Lopaka design (menu_screen_u8g2.cpp), 5 fit on the screen
MENU_ITEMS = (
    "PREDVOLBY",
    "ULOZIT PREDVOLBU",
    "AUTO HLEDANI",
    "NALEZENE STANICE",
    "RDS INFO",
    "ZPET",
)
MENU_VISIBLE = 5


def drawScanScreen(
    oled: SH1106, frame: int = 0, freq: float = 87.5, count: int = 0, name: str = ""
):

    oled.fill(0)
    # header_bg
    oled.fill_rect(0, 0, 128, 10, 1)

    # title
    u8text.text(oled, font_5x7, 2, 8, "AUTO HLEDANI", 2)

    # dots: three rings, the one at `frame` jumps up (loading animation)
    for i in range(3):
        y = 26 if i == frame % 3 else 30
        oled.ellipse(52 + i * 12, y, 3, 3, 1)

    # freq + station name (if the station sends RDS)
    s = f"{freq:.1f} MHz {name}".strip()
    u8text.text(oled, font_5x7, (128 - u8text.width(font_5x7, s)) // 2, 47, s)

    # count
    u8text.text(oled, font_5x7, 34, 59, f"NALEZENO: {count}")

    oled.show()


def scan_stations(i2c, oled, int_pin=None):
    """Seeks through the whole band from 87.5 MHz up, returns (freq, name) pairs.
    The screen is redrawn only between seeks: no I2C traffic during a seek (errata)."""
    set_frequency(i2c, 87.5, int_pin)
    stations = []
    drawScanScreen(oled, 0, 87.5, 0)
    for frame in range(1, 61):  # safety limit, the band never has that many stations
        found, freq, rssi = seek(i2c, up=True, wrap=False, int_pin=int_pin)
        if not found:  # SF/BL = 1 -> reached 108 MHz
            break
        drawScanScreen(oled, frame, freq, len(stations) + 1)
        # wait for the RDS station name, stations without RDS cost the full timeout
        rds_reset()
        start = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), start) < RDS_WAIT_MS:
            if rds_update(i2c):
                break
            time.sleep_ms(20)
        stations.append((freq, ps_name))
        drawScanScreen(oled, frame, freq, len(stations), ps_name)
    return stations


RDS_WAIT_MS = 2000  # how long the scan waits for each station's name

PRESETS_FILE = "presets.json"
STATIONS_FILE = "stations.json"  # result of the last AUTO HLEDANI
PRESET_COUNT = 10


def load_presets() -> list:
    """List of PRESET_COUNT slots: [freq * 10, name] or None when empty."""
    try:
        with open(PRESETS_FILE) as f:
            presets = json.load(f)
        if isinstance(presets, list) and len(presets) == PRESET_COUNT:
            return presets
    except (OSError, ValueError):  # no file yet or a broken one
        pass
    return [None] * PRESET_COUNT


def save_presets(presets):
    with open(PRESETS_FILE, "w") as f:
        json.dump(presets, f)


def load_stations() -> list:
    """[[freq, name], ...] from the last scan, [] when no scan was saved yet."""
    try:
        with open(STATIONS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def save_stations(stations):
    with open(STATIONS_FILE, "w") as f:
        json.dump(stations, f)


def station_items(stations):
    """Menu rows like " 94.6 CRO RZ", ZPET at the end."""
    return tuple(f"{f:>5.1f} {n}" for f, n in stations) + ("ZPET",)


def preset_items(presets):
    """Menu rows like the Lopaka design: "P1  CRO RZ       94.6"."""
    return tuple(
        f"P{i + 1:<2} {p[1]:<12}{p[0] / 10:>6.1f}" if p else f"P{i + 1:<2} ---"
        for i, p in enumerate(presets)
    ) + ("ZPET",)


def preset_of(presets, freq10):
    """Badge for the main screen, e.g. "P3", or "" when freq is not a preset."""
    for i, p in enumerate(presets):
        if p and p[0] == freq10:
            return f"P{i + 1}"
    return ""


def wrap(s, n):
    """Splits s into lines of at most n characters at spaces."""
    lines = [""]
    for w in s.split():
        if lines[-1] and len(lines[-1]) + 1 + len(w) > n:
            lines.append(w)
        else:
            lines[-1] = f"{lines[-1]} {w}".strip()
    return lines


def drawRdsScreen(oled: SH1106, freq: float = 87.5):

    oled.fill(0)
    # header_bg
    oled.fill_rect(0, 0, 128, 10, 1)
    u8text.text(oled, font_5x7, 2, 8, "RDS", 2)
    u8text.text(oled, font_5x7, 77, 8, f"{freq:.1f} MHz", 2)

    # station name
    u8text.text(oled, font_profont12, 2, 22, ps_name or "---")

    # radiotext, 3 lines of 25 characters
    for i, line in enumerate(wrap(rt_text(), 25)[:3]):
        u8text.text(oled, font_5x7, 2, 32 + i * 9, line)

    # bottom_sep
    oled.hline(0, 53, 128, 1)
    u8text.text(oled, font_5x7, 2, 62, "PTY: " + PTY_NAMES[pty])
    if ct:
        s = "CT " + ct
        u8text.text(oled, font_5x7, 126 - u8text.width(font_5x7, s), 62, s)

    oled.show()


def drawMenuScreen(
    oled: SH1106,
    freq: float = 87.5,
    selected: int = 0,
    items: tuple = MENU_ITEMS,
    title: str = "MENU",
):

    oled.fill(0)
    # header_bg
    oled.fill_rect(0, 0, 128, 10, 1)

    # title
    u8text.text(oled, font_5x7, 2, 8, title, 2)

    # freq
    u8text.text(oled, font_5x7, 77, 8, f"{freq:.1f} MHz", 2)

    # first visible item, the list scrolls when the selection goes below the 5th row
    first = max(0, selected - MENU_VISIBLE + 1)

    for row in range(min(MENU_VISIBLE, len(items))):
        i = first + row
        y = 11 + row * 10
        if i == selected:
            # sel_bg
            oled.fill_rect(0, y, 122, 10, 1)
            u8text.text(oled, font_5x7, 3, y + 8, items[i], 2)
        else:
            u8text.text(oled, font_5x7, 3, y + 8, items[i])

    # scroll_track
    oled.line(126, 12, 126, 63, 1)

    # scroll_thumb (whole track when everything fits on the screen)
    if len(items) > MENU_VISIBLE:
        thumb_h = 52 * MENU_VISIBLE // len(items)
        thumb_y = 12 + first * (52 - thumb_h) // (len(items) - MENU_VISIBLE)
    else:
        thumb_h = 52
        thumb_y = 12
    oled.fill_rect(125, thumb_y, 3, thumb_h, 1)

    oled.show()


def main():
    # Si4703 shares I2C0 with the OLED: its reset toggles SDA/SCL as GPIO, so it must run before the OLED is created
    i2c = hw_reset()
    found = i2c.scan()
    print("I2C devices:", [hex(a) for a in found])
    if ADDR not in found:
        print("Si4703 not found at 0x10 - check wiring, power, SEN=1 and RST.")
        return
    power_up(i2c)
    int_pin = Pin(INT_PIN, Pin.IN, Pin.PULL_UP) if INT_PIN is not None else None

    oled = SH1106_I2C(128, 64, i2c, addr=OLED_ADDR)

    enc = RotaryIRQ(
        pin_num_clk=ENC_CLK,
        pin_num_dt=ENC_DT,
        half_step=True,
        min_val=875,
        max_val=1080,
        range_mode=Rotary.RANGE_BOUNDED,
    )
    enc2 = RotaryIRQ(
        pin_num_clk=ENC2_CLK,
        pin_num_dt=ENC2_DT,
        half_step=True,
        min_val=0,
        max_val=15,
        range_mode=Rotary.RANGE_BOUNDED,
    )
    mute_button = Button(ENC2_SW)  # pressing the volume encoder toggles mute
    muted = False
    menu_button = Button(ENC_SW)  # pressing the tuning encoder opens the menu
    # None = main screen, "menu", "stations" (scan result), "presets", "save", "rds"
    mode = None
    lastSelected = 0
    menu_items = MENU_ITEMS
    menu_title = "MENU"
    stations = load_stations()
    presets = load_presets()
    lastRdsVersion = -1
    lastRdsDraw = 0
    enc2.set(value=3)  # start audible, like si4703_init.py
    set_volume(i2c, enc2.value())
    set_frequency(i2c, enc.value() / 10, int_pin)
    rssi = get_rssi(i2c)
    drawMainScreen(oled, enc.value() / 10, enc2.value(), rssi, preset=preset_of(presets, enc.value()))
    last = enc.value()
    lastVolume = enc2.value()
    lastRssiRead = time.ticks_ms()
    print("Press Ctrl+C to stop.")

    try:
        while True:
            if mode == "rds":
                # RDS INFO: live station data, a press goes back to the main screen
                rds_update(i2c)
                if rds_version != lastRdsVersion and time.ticks_diff(time.ticks_ms(), lastRdsDraw) > 300:
                    lastRdsVersion = rds_version
                    lastRdsDraw = time.ticks_ms()
                    drawRdsScreen(oled, last / 10)
                if menu_button.was_pressed():
                    mode = None
                    enc.set(min_val=875, max_val=1080, value=last)
                    drawMainScreen(oled, last / 10, lastVolume, rssi, ps_name, muted, preset_of(presets, last))
                time.sleep_ms(20)
                continue

            if mode is not None:
                # in the menu the tuning encoder moves the selection instead of tuning
                selected = enc.value()
                if selected != lastSelected:
                    lastSelected = selected
                    drawMenuScreen(oled, last / 10, selected, menu_items, menu_title)

                if menu_button.was_pressed():
                    item = menu_items[selected]
                    old_mode = mode
                    tune = None  # frequency * 10 to tune to and leave the menu
                    if item == "ZPET":
                        tune = last  # retune: the scan left the chip on another frequency
                    elif mode == "menu":
                        if item == "AUTO HLEDANI":
                            stations = scan_stations(i2c, oled, int_pin)
                            print("Found:", stations)
                            save_stations(stations)
                            mode, menu_title = "stations", "STANICE"
                            menu_items = station_items(stations)
                        elif item == "NALEZENE STANICE":
                            # the saved list from the last scan, no need to scan again
                            mode, menu_title = "stations", "STANICE"
                            menu_items = station_items(stations)
                        elif item == "PREDVOLBY":
                            mode, menu_title = "presets", "PREDVOLBY"
                            menu_items = preset_items(presets)
                        elif item == "ULOZIT PREDVOLBU":
                            mode, menu_title = "save", "ULOZIT"
                            menu_items = preset_items(presets)
                        elif item == "RDS INFO":
                            mode = "rds"
                            lastRdsVersion = -1  # draw right away
                    elif mode == "stations":
                        tune = round(stations[selected][0] * 10)
                    elif mode == "presets":
                        if presets[selected]:  # empty slot: stay in the list
                            tune = presets[selected][0]
                    elif mode == "save":
                        presets[selected] = [last, ps_name]
                        save_presets(presets)
                        print("Saved P%d:" % (selected + 1), presets[selected])
                        tune = last

                    if tune is not None:
                        if tune != last or old_mode == "stations" or item == "ZPET":
                            last = tune
                            set_frequency(i2c, last / 10, int_pin)
                            rds_reset()
                            rssi = get_rssi(i2c)
                        mode = None
                        menu_items, menu_title = MENU_ITEMS, "MENU"
                        # give the encoder back its frequency range
                        enc.set(min_val=875, max_val=1080, value=last)
                        drawMainScreen(oled, last / 10, lastVolume, rssi, ps_name, muted, preset_of(presets, last))
                    elif mode != old_mode and mode != "rds":
                        # opened a sub-list: the encoder now counts its rows
                        lastSelected = 0
                        enc.set(min_val=0, max_val=len(menu_items) - 1, value=0)
                        drawMenuScreen(oled, last / 10, 0, menu_items, menu_title)

                time.sleep_ms(20)
                continue

            val = enc.value()
            volume = enc2.value()
            redraw = False
            if val != last or volume != lastVolume:
                if val != last:
                    set_frequency(i2c, val / 10, int_pin)
                    rds_reset()
                    rssi = get_rssi(i2c)
                if volume != lastVolume:
                    set_volume(i2c, volume)
                last = val
                lastVolume = volume
                redraw = True

            if mute_button.was_pressed():
                muted = not muted
                set_mute(i2c, muted)
                redraw = True

            if time.ticks_diff(time.ticks_ms(), lastRssiRead) > 500:
                lastRssiRead = time.ticks_ms()
                newRssi = get_rssi(i2c)
                if rssi_bars(newRssi) != rssi_bars(rssi):
                    redraw = True
                rssi = newRssi

            if rds_update(i2c):
                print("RDS:", ps_name)
                redraw = True

            if redraw:
                drawMainScreen(oled, val / 10, volume, rssi, ps_name, muted, preset_of(presets, val))

            if menu_button.was_pressed():
                mode = "menu"
                lastSelected = 0
                # the tuning encoder now counts menu items, frequency stays in `last`
                enc.set(min_val=0, max_val=len(MENU_ITEMS) - 1, value=0)
                drawMenuScreen(oled, last / 10, 0, MENU_ITEMS, "MENU")

            time.sleep_ms(20)

    except KeyboardInterrupt:
        print("\nProgram stopped. Exiting...")
        oled.fill(0)
        oled.show()
        time.sleep_ms(200)
        oled.poweroff()


if __name__ == "__main__":
    main()
