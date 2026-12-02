# rpi5-fan-curve

Verzió: 0.1.0

Fokozatos ventilátorvezérlés a Raspberry Pi 5 aktív hűtőjéhez. A kernel csak 4 fix
fokozatot ismer (0/75/125/175/250 PWM), ezért rövid terheléscsúcsoknál a ventilátor
fel-le ugrál. Ez a szolgáltatás folyamatos görbét követ, simított hőmérséklettel és
korlátozott változási sebességgel.

## Görbe

| °C | 50 | 55 | 60 | 65 | 70 | 75 | 78 | 80 |
|---|---|---|---|---|---|---|---|---|
| PWM | 30 | 40 | 55 | 75 | 110 | 170 | 230 | 255 |

- PWM 30 (~1100 fordulat/perc) álló helyzetből is elindítja a ventilátort (mérve 2026-12-02).
- Simítás: melegedéskor kb. 17, hűléskor kb. 40 másodperces időállandó; emelés legfeljebb 10, csökkentés legfeljebb 3 PWM lépésenként (2 mp).
- Ha a kernel közben felülírja a sebességet, 0,2 másodpercen belül visszaírja.
- 80 °C felett azonnal teljes sebesség.

## Biztonság

Futás közben a kernel saját fokozatait 80,5/81/81,5/82 °C-ra emeli: ha a szolgáltatás
leállna, a kernel ezeknél teljes sebességre kapcsol. Az eredeti fokozatokat előbb
elmenti (`/run/rpi5-fan-curve/original-trips`), és leálláskor, vagy egy félbeszakadt
futás utáni következő induláskor visszaállítja. Ha a visszaadás bármely lépése
hibázik, a ventilátor teljes sebességre áll.

## Telepítés és tesztek

```bash
./install.sh
timeout 60 python3 -m unittest discover -s tests -q
```

Napló: `journalctl -u rpi5-fan-curve`. Leállítás (a kernel veszi át): `sudo systemctl stop rpi5-fan-curve`.
