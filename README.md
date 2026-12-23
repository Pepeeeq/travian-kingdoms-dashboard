# Travian Kingdoms — lokální dashboard

Lokální český dashboard pro Travian Kingdoms s přehledem surovin, jednotek a **Nočním plánem**.

Repozitář obsahuje pouze runtime dashboardu, desktopový launcher, userscript, oficiální ikony surovin a jednotek a tento návod. Neobsahuje testy, herní databáze, zálohy, virtuální prostředí ani vývojové poznámky.

## Funkce

- vesnice, skutečné zásoby a produkce surovin s odhadem „Plné za…“ přímo v přehledu;
- přepínač **Suroviny a produkce / Jednotky / Noční plán**;
- souhrn vojska za účet a jednotlivé vesnice s oficiálními ikonami;
- domácí jednotky, podpora, vojsko na cestě a mimo vesnici podle rasy a typu;
- stavební fronty a ekonomická doporučení;
- **Noční plán**: zadej čas probuzení a dashboard spočítá, co udělat před spaním, aby ti přes noc nepřetekly sklady nebo nedošlo obilí;
- přehled nocí: přetečení bez zásahu vs. s plánem, zásilky obchodníky, dokončení staveb, Vyčkávací smyčka, průběh noci a ranní briefing;
- příchozí a odchozí pohyby; obchodníci a jejich volná kapacita;
- **doporučené okamžité transporty pro dřívější stavbu nebo zamezení přetečení**; po odeslání stejné zásilky doporučení automaticky zmizí, protože server pozná zásilku již na cestě;
- vícesurovinové zásilky s kontrolou cesty, nosnosti, rezervy zdroje a kapacity cíle při příjezdu;
- **nativní desktopová aplikace `TravianDashboard.exe`** – dashboard se otevře ve vlastním okně bez prohlížeče.

Dashboard je pasivní. **Nikdy neodesílá zásilky, stavby, výcvik ani jiné herní akce.** Všechna doporučení se provádějí ručně ve hře.

## Rychlé spuštění – desktopová aplikace (EXE)

1. Spusť `TravianDashboard.exe` (dvojklikem).
2. Aplikace spustí lokální server na `127.0.0.1:8000` a otevře nativní okno (Microsoft Edge WebView2, který je součástí Windows 10/11).
3. Databáze `tk_dashboard.db` se hledá vedle EXE (nebo v zapamatované složce projektu). Pokud aplikaci přesuneš jinam, launcher si zapamatuje složku s databází.
4. Pokud na portu 8000 běží starší verze tohoto dashboardu (`uvicorn server:app`), launcher ji po ověření procesu ukončí a nahradí novou verzí. Cizí aplikace na portu 8000 se nikdy neukončují – v takovém případě se dashboard spustí na nejbližším volném portu (číslo portu uvidíš v názvu okna).
5. Po zavření okna se lokální server ukončí. Log je v `%LOCALAPPDATA%\TravianKingdomsDashboard\desktop.log`.

EXE je sestavený PyInstallerem jako jeden soubor; WebView2 runtime je na Windows 11 už nainstalovaný. Při prvním spuštění může Windows SmartScreen zobrazit upozornění na nepodepsanou aplikaci (*Další informace → Přesto spustit*).

### Znovu sestavit EXE

```bat
build_exe.bat
```

Skript nainstaluje závislosti z `requirements.txt` a `requirements-desktop.txt` (`pywebview`, `pyinstaller`) a vytvoří `TravianDashboard.exe`. Ikona je v `assets/app.ico`.

## Spuštění v prohlížeči (bez EXE)

1. Stáhni repozitář přes **Code → Download ZIP** a rozbal jej, nebo použij `git clone`.
2. Spusť `start.bat`.
3. Při prvním startu se vytvoří `.venv`, nainstalují závislosti a spustí server.
4. Otevře se `http://127.0.0.1:8000`. Okno serveru nech běžet.

CSS je součástí balíčku (`static/app.css`), dashboard tedy po načtení nepotřebuje internet ani CDN. Internet je potřeba jen pro instalaci Python balíčků a samotnou hru.

Pokud dashboard už běží, `start.bat` jej rozpozná a pouze otevře prohlížeč místo spuštění duplicitního serveru.

## Požadavky

- **EXE:** Windows 10/11 s WebView2 (Edge); Python není potřeba.
- **Prohlížeč / server:** Python 3.10 nebo novější (doporučeno 3.11), Tampermonkey, port `127.0.0.1:8000`.

## Ruční spuštění serveru

Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Linux / macOS:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

Poté otevři `http://127.0.0.1:8000`.

## Instalace userscriptu 1.4.2

1. Nainstaluj [Tampermonkey](https://www.tampermonkey.net/).
2. Vytvoř nový userscript a zkopíruj do něj celý `travian-dashboard.user.js`.
3. Povol jej pro `kingdoms.com` a herní subdomény.
4. Povol připojení k `127.0.0.1`/`localhost`, pokud jej Tampermonkey vyžádá.
5. Přihlas se do hry a obnov herní stránku.
6. Otevři dashboard. Po prvních herních paketech se objeví vesnice, doporučení a noční plán.

Userscript pouze zachytává kopie herních `fetch`/XHR odpovědí a používá read-only dotazy. Data posílá pouze na `http://127.0.0.1:8000/ingest`. Verze 1.4.2 navíc obnovuje read-only `cache:get` každé 3 sekundy, takže dashboard zůstává čerstvý i bez dalšího obnovení herní stránky. Po instalaci stačí jednou obnovit hru a potom už nemusíš obnovovat nic.

## Noční plán

V záložce **Noční plán** zadej čas, kdy ráno vstáváš (nebo klikni na předvolbu 05:00–09:00). Plán se spočítá z aktuálního snapshotu a sám se aktualizuje při nových datech ze hry.

Plán ukazuje:

- **Před spaním** – konkrétní kroky, které je potřeba udělat ručně před spaním:
  - zásilky obchodníky, které přesunou suroviny, jež by jinak přes noc přetekly (cílem je vesnice s bezpečnou kapacitou při příjezdu);
  - doplnění obilí, pokud by některé vesnici mělo dojít (zásilka musí stihnout dorazit před vyčerpáním);
  - návrh přidat doporučenou stavbu do volné **Vyčkávací smyčky**, aby se spustila automaticky po uvolnění fronty;
  - okamžité dokončení zdarma, pokud stavba končí do 5 minut;
  - spuštění stavby, pokud je fronta volná a suroviny stačí.
- **Automaticky přes noc** – co se stane bez tvého zásahu (dokončení staveb, start Vyčkávací smyčky, příchozí zásilky).
- **Průběh noci** – chronologická časová osa od teď do probuzení.
- **Ranní briefing** – co tě čeká po probuzení: plné sklady, přetékající suroviny, dojídající obilí, běžící fronty, čekající Vyčkávací smyčka, doporučená stavba k okamžitému spuštění, dokončení zdarma a návraty obchodníků.
- **Přehled vesnic do rána** – aktuální zásoby → odhad po probuzení, kapacita, ztráta bez plánu vs. s plánem, odeslané a přijaté suroviny.

Výpočet respektuje kapacity skladů a sýpek, dokončení staveb ve stavební frontě, příchozí zásilky rozpoznané ze hry, volné obchodníky, nosnost, rychlost, dobu cesty, rezervu zdroje pro Vyčkávací smyčku a zápornou spotřebu obilí. Plán je konzervativní doporučení, ne důkaz globálního optima; útoky, loupeže, obchod s cizími hráči a ruční změny po snapshotu modelované nejsou. Vyčkávací smyčka se modeluje jako automatický start po uvolnění fronty a dosažení ceny – pokud ve hře neběží, skutečný start se může posunout. Všechna omezení jsou přímo v dashboardu v sekci *Jak se plán počítá & omezení*.

Výsledek je dostupný i jako read-only API: `GET /api/night-plan?wake=07:00` (nebo `wake_ts=<unix čas>` pro pevný cíl). API i stránka jsou pouze pro čtení.

## Doporučení obchodníků

Panel **Doporučené přepravy** používá přímé herní hodnoty:

- `Merchants.max`, `inOffers`, `inTransport`, `carry` a `speed`;
- skutečné souřadnice vesnic a dobu cesty;
- aktuální cenu a čas další stavby;
- rezervu zdrojové vesnice, aby kvůli odeslání nepřestala stavět;
- kapacitu cílového skladu při příjezdu;
- sdílené obchodníky a zásoby, aby se stejná surovina neutratila dvakrát.

Zásilka může obsahovat více surovin najednou. Neznámá data se nedoplňují odhadem. **Zásilky se neodesílají automaticky.**

## Přehled jednotek

Přepínač v horní části dashboardu mění celou stránku mezi surovinami, jednotkami a nočním plánem. Vojenský režim zobrazuje souhrn účtu, jednotky podle vesnic a detail s aktivními pohyby vojsk. Vesnice bez jednotek se v tomto přehledu nezobrazují. Rasa a typ se berou z každého záznamu vojska, takže cizí podpora nedědí název ani ikonu domácí rasy. Karty jsou kompaktní a aktuální typy se vejdou na jeden desktopový řádek; dlouhé názvy mají plný text v tooltipu. Přírodní podpora (`tribeId=4`) se nezobrazuje ani nezapočítává do součtů.

**Přítomno** je domácí vojsko plus podpora ve vesnici kromě přírody. **Na cestě** a **Mimo** jsou samostatné kategorie vlastního vojska. Při neúplné kolekci se dotčené hodnoty zobrazí jako `?`, nikoli jako falešná nula. Názvy jednotek a budov odpovídají [oficiální české lokalizaci herního klienta](https://static.kingdoms.com/game/0.120.33/lang/cz.js).

## Ukázková data, vymazání a debug

Prostředí je zjednodušené: hlavička, patička, nadpis souhrnu jednotek a blok omezení jsou skryté. Ukázková data a vymazání databáze jsou pouze diagnostické funkce v kódu; pro opětovné načtení skutečných dat obnov hru a vyčkej na nové pakety.

## Uložení a soukromí

Snapshot se ukládá do lokálního `tk_dashboard.db` vedle `server.py` (u EXE vedle `TravianDashboard.exe`). Databáze není určena ke sdílení a je v `.gitignore`. Zvolený čas probuzení se ukládá pouze lokálně v profilu WebView2 / prohlížeče.

Vlastní cestu k databázi lze nastavit proměnnou `TK_DASHBOARD_DB`. Server spouštěj pouze na `127.0.0.1`; nevystavuj jej bez dalšího zabezpečení na veřejné IP adrese.

## Řešení problémů

### Dashboard nemá data

- Ověř `http://127.0.0.1:8000/api/state` a `http://127.0.0.1:8000/api/health`.
- Ověř povolený userscript 1.4.1 a obnovení herní stránky po instalaci.
- V herní konzoli hledej zprávy `[TK dashboard]`.
- Projdi ve hře vesnice a budovy, aby hra odeslala další odpovědi.

### Chybí stavební doporučení nebo noční plán hlásí neúplná data

Některé výpočty vyžadují úplná data všech vesnic a přesnou produkci hrdiny. Obnov hru a vyčkej na read-only dotazy. Chybějící hodnoty se záměrně nedoplňují odhadem.

### EXE se nespustí nebo nejde otevřít okno

- Zkontroluj log `%LOCALAPPDATA%\TravianKingdomsDashboard\desktop.log`.
- Pokud chybí WebView2, nainstaluj *Microsoft Edge WebView2 Runtime*; launcher se jinak pokusí otevřít okno aplikace v Edge.
- Port 8000 může být obsazený cizí aplikací – dashboard se pak spustí na jiném portu (viz název okna).

### Port 8000 je obsazený jinou aplikací

Ukonči tuto aplikaci, nebo spusť server na jiném portu:

```bash
python -m uvicorn server:app --host 127.0.0.1 --port 8001
```

Při trvalé změně portu uprav `INGEST_URL` v userscriptu a otevírej dashboard na odpovídajícím portu.

## Aktualizace

```bash
git pull
```

Potom restartuj server nebo EXE, aktualizuj userscript v Tampermonkey a obnov hru i dashboard.

## Struktura

```text
server.py                    FastAPI, SQLite, stav dashboardu a API nočního plánu
night_plan.py                výpočty nočního plánu (přetečení, zásilky, briefing)
optimizer.py                 ekonomická simulace a doporučení
transport.py                 okamžité obchodní zásilky a overflow
desktop.py                   nativní launcher (pywebview + lokální server)
TravianDashboard.exe         sestavená desktopová aplikace (Windows)
build_exe.bat                opakovatelné sestavení EXE
assets/app.ico               ikona aplikace
static/index.html            webové rozhraní
static/app.css               lokální CSS (bez CDN)
static/icons/                oficiální ikony čtyř surovin
static/units/                katalog a oficiální ikony jednotek všech ras
travian-dashboard.user.js    read-only userscript 1.4.1
requirements.txt             Python závislosti serveru
requirements-desktop.txt     závislosti pro sestavení EXE
start.bat                    spuštění a znovupoužití serveru na Windows
```
