# Travian Kingdoms — lokální dashboard

Stabilní lokální český dashboard.

Repozitář obsahuje pouze runtime dashboardu, userscript, oficiální ikony surovin a jednotek a tento návod. Neobsahuje testy, herní databáze, zálohy, virtuální prostředí ani vývojové poznámky.

## Funkce

- vesnice, skutečné zásoby a produkce surovin;
- přepínač **Suroviny a produkce / Jednotky**;
- souhrn vojska za účet a jednotlivé vesnice s oficiálními ikonami;
- domácí jednotky, podpora, vojsko na cestě a mimo vesnici podle rasy a typu;
- stavební fronty a ekonomická doporučení;
- příchozí a odchozí pohyby;
- obchodníci a jejich volná kapacita;
- **doporučené okamžité transporty pro dřívější stavbu nebo zamezení přetečení**;
- vícesurovinové zásilky s kontrolou cesty, nosnosti, rezervy zdroje a kapacity cíle při příjezdu.

Dashboard je pasivní. **Nikdy neodesílá zásilky, stavby, výcvik ani jiné herní akce.** Všechna doporučení se provádějí ručně ve hře.

## Požadavky

- Python 3.10 nebo novější (doporučeno 3.11);
- prohlížeč s Tampermonkey;
- internet pro instalaci Python balíčků, načtení Tailwind CSS a hru;
- port `127.0.0.1:8000` pro lokální server.

## Spuštění na Windows

1. Stáhněte repozitář přes **Code → Download ZIP** a rozbalte jej, nebo použijte `git clone`.
2. Spusťte `start.bat`.
3. Při prvním startu se vytvoří `.venv`, nainstalují závislosti a spustí server.
4. Otevře se `http://127.0.0.1:8000`. Okno serveru nechte běžet.

Pokud dashboard už běží, `start.bat` jej rozpozná a pouze otevře prohlížeč místo spuštění duplicitního serveru.

## Ruční spuštění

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

Poté otevřete `http://127.0.0.1:8000`.

## Instalace userscriptu 1.4.1

1. Nainstalujte [Tampermonkey](https://www.tampermonkey.net/).
2. Vytvořte nový userscript a zkopírujte do něj celý `travian-dashboard.user.js`.
3. Povolte jej pro `kingdoms.com` a herní subdomény.
4. Povolte připojení k `127.0.0.1`/`localhost`, pokud jej Tampermonkey vyžádá.
5. Přihlaste se do hry a obnovte herní stránku.
6. Obnovte také dashboard. Po prvních herních paketech se objeví vesnice a doporučení.

Userscript pouze zachytává kopie herních `fetch`/XHR odpovědí a používá read-only dotazy. Data posílá pouze na `http://127.0.0.1:8000/ingest`.

## Doporučení obchodníků

Panel **Doporučené přepravy** používá přímé herní hodnoty:

- `Merchants.max`, `inOffers`, `inTransport`, `carry` a `speed`;
- skutečné souřadnice vesnic a dobu cesty;
- aktuální cenu a čas další stavby;
- rezervu zdrojové vesnice, aby kvůli odeslání nepřestala stavět;
- kapacitu cílového skladu při příjezdu;
- sdílené obchodníky a zásoby, aby se stejná surovina neutratila dvakrát.

Zásilka může obsahovat více surovin najednou. Nedostatek se počítá v čase skutečného zahájení stavby a kapacita se kontroluje při příjezdu. Neznámá data se nedoplňují odhadem.

**Zásilky se neodesílají automaticky.** Panel pouze říká, co a kdy máte odeslat ručně. Tato backup varianta záměrně neobsahuje planner ani předpovědi externích událostí.

## Přehled jednotek

Přepínač v horní části dashboardu mění celou stránku mezi surovinami a jednotkami. Vojenský režim zobrazuje souhrn účtu, jednotky podle vesnic a detail s aktivními pohyby vojsk. Rasa a typ se berou z každého záznamu vojska, takže cizí podpora nedědí název ani ikonu domácí rasy. Karty jsou kompaktní a aktuální typy se vejdou na jeden desktopový řádek; dlouhé názvy mají plný text v tooltipu. Přírodní podpora (`tribeId=4`) se nezobrazuje ani nezapočítává do součtů.

**Přítomno** je domácí vojsko plus podpora ve vesnici kromě přírody. **Na cestě** a **Mimo** jsou samostatné kategorie vlastního vojska. Při neúplné kolekci se dotčené hodnoty zobrazí jako `?`, nikoli jako falešná nula. Data se obnovují ze stejných read-only herních paketů jako zbytek dashboardu. Názvy jednotek a budov odpovídají [oficiální české lokalizaci herního klienta](https://static.kingdoms.com/game/0.120.33/lang/cz.js).

## Ukázková data a vymazání

Tlačítko **Načíst ukázková data** nahradí aktuální snapshot ukázkovými vesnicemi. **Vymazat data** trvale odstraní lokálně uložený snapshot. Pro opětovné načtení skutečných dat obnovte hru a vyčkejte na nové pakety.

## Uložení a soukromí

Snapshot se ukládá do lokálního `tk_dashboard.db` vedle `server.py`. Databáze není určena ke sdílení a je v `.gitignore`.

Vlastní cestu lze nastavit proměnnou `TK_DASHBOARD_DB`. Server spouštějte pouze na `127.0.0.1`; nevystavujte jej bez dalšího zabezpečení na veřejné IP adrese.

## Řešení problémů

### Dashboard nemá data

- Ověřte `http://127.0.0.1:8000/api/state`.
- Ověřte povolený userscript 1.4.1 a obnovení herní stránky po instalaci.
- V herní konzoli hledejte zprávy `[TK dashboard]`.
- Projděte ve hře vesnice a budovy, aby hra odeslala další odpovědi.

### Chybí stavební doporučení

Některé výpočty vyžadují úplná data všech vesnic a přesnou produkci hrdiny. Obnovte hru a vyčkejte na read-only dotazy. Chybějící hodnoty se záměrně nedoplňují odhadem.

### Port 8000 je obsazený jinou aplikací

Ukončete tuto aplikaci, nebo spusťte server na jiném portu:

```bash
python -m uvicorn server:app --host 127.0.0.1 --port 8001
```

Při trvalé změně portu upravte `INGEST_URL` v userscriptu a otevírejte dashboard na odpovídajícím portu.

## Aktualizace

```bash
git pull
```

Potom restartujte server, aktualizujte userscript v Tampermonkey a obnovte hru i dashboard.

## Struktura

```text
server.py                    FastAPI, SQLite a stav dashboardu
optimizer.py                 ekonomická simulace a doporučení
transport.py                 okamžité obchodní zásilky a overflow
static/index.html            webové rozhraní
static/icons/                oficiální ikony čtyř surovin
static/units/                katalog a oficiální ikony jednotek všech ras
travian-dashboard.user.js    read-only userscript 1.4.1
requirements.txt             Python závislosti
start.bat                    spuštění a znovupoužití serveru na Windows
```
