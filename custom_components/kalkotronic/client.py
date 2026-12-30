"""Client HTTP per il webserver ESP8266 dei sistemi Kalkotronic."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
import html as html_lib
import logging
import re
import time
from typing import Any
from urllib.parse import quote_plus, urlencode

import aiohttp
from yarl import URL

from homeassistant.helpers.update_coordinator import UpdateFailed

from .const import (
    CONNECT_TIMEOUT,
    DEFAULT_SUBNET,
    FAILURE_LOG_THRESHOLD,
    REBOOT_WAIT,
    RECOVERY_COOLDOWN,
    REQUEST_PAUSE,
    REQUEST_RETRIES,
    REQUEST_TIMEOUT,
    STALE_FACTOR,
    STALE_MIN,
    SYNC_ATTEMPTS,
    SYNC_RETRY_DELAY,
    SYNC_TOLERANCE,
    SYNC_VERIFY_DELAY,
)

_LOGGER = logging.getLogger(__name__)

# Se uno di questi testi compare nella risposta, l'ESP sta servendo il portale
# di configurazione wifi (WiFiManager) invece dei dati dell'impianto. Dopo un
# crash l'ESP resta connesso al wifi ma serve la pagina principale del portale
# (titolo KT_config_AP, pulsanti Configura WiFi / Info / Reset / Connessione
# Diretta) per qualunque URL: "wifisave" compare solo nel form di /wifi, per
# questo da solo non bastava.
PORTAL_MARKERS = ("wifisave", "wifimanager", "kt_config_ap")

# Pagine del form wifi del portale: /0wifi è la variante senza scansione delle
# reti (più leggera per l'ESP), /wifi quella standard
PORTAL_FORM_PATHS = ("0wifi", "wifi")

# Campi del form che l'integrazione imposta sempre con i propri valori: rete
# e password, e l'IP statico, che deve restare quello interrogato da HA
MANAGED_FIELDS = ("s", "p", "ip")

# Valore inviato nel campo "blynk" del portale di configurazione: è lo stesso
# usato dalla v0.4. L'integrazione non usa Blynk, ma il portale si aspetta il campo.
BLYNK_TOKEN = "YOUR_BLYNK_TOKEN"

# Pagine dei dati frequenti, lette a intervalli diversi per alleggerire l'ESP
PAGE_FAST = "CaricaDatiImp"
PAGE_HOME = "Home"
PAGE_ENERGY = "Consumielettrici"

# Se uno di questi valori di CaricaDatiImp cambia, la Home viene riletta subito
# anche se il suo intervallo non è scaduto: System Problem resta reattivo
HOME_TRIGGERS = ("status_message", "temp_alarms", "fuse_alarms")


@dataclass
class SyncResult:
    """Esito della sincronizzazione dell'orario.

    verified: True se la rilettura conferma l'orario, False se dopo tutti i
    tentativi il dispositivo segna un orario diverso o non risponde, None se la
    Home non contiene un orario riconoscibile (verifica non possibile).
    """

    verified: bool | None
    attempts: int
    device_datetime: datetime | None


class KalkotronicClient:
    """Client verso il webserver dell'impianto.

    Tutte le richieste (polling, pulsante, servizi, recupero wifi) passano da
    qui: sono serializzate, distanziate di almeno REQUEST_PAUSE secondi e fatte
    ciascuna su una connessione nuova, perché l'ESP8266 regge male sia la
    concorrenza sia il riuso delle connessioni keep-alive.
    """

    def __init__(
        self,
        host: str,
        wifi_ssid: str | None = None,
        wifi_password: str | None = None,
        gateway: str | None = None,
        subnet: str | None = None,
        fast_interval: int = 120,
        home_interval: int = 600,
        energy_interval: int = 1800,
    ) -> None:
        self._host = host
        # Intervallo (secondi) e tenuta del dato per ogni pagina frequente.
        # Home ed energia non possono essere letti più spesso del ciclo base.
        self._intervals = {
            PAGE_FAST: fast_interval,
            PAGE_HOME: max(home_interval, fast_interval),
            PAGE_ENERGY: max(energy_interval, fast_interval),
        }
        self._stale = {
            page: max(STALE_MIN, STALE_FACTOR * interval)
            for page, interval in self._intervals.items()
        }
        # Istante (monotonic) dell'ultima lettura riuscita di ogni pagina
        self._page_read: dict[str, float] = {}
        self._ssid = wifi_ssid or None
        self._password = wifi_password or None
        self._gateway = gateway or None
        self._subnet = subnet or DEFAULT_SUBNET

        self._session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._recovery_lock = asyncio.Lock()
        self._last_request = float("-inf")
        self._last_recovery = float("-inf")

        # Ultimo valore valido per chiave: {chiave: (valore, istante, pagina)}
        self._cache: dict[str, tuple[Any, float, str]] = {}
        # Cicli falliti consecutivi per pagina, per un logging non ripetitivo
        self._failures: dict[str, int] = {}
        # Ultimi dati giornalieri validi (info dispositivo e rinvio manutenzione)
        self._daily_cache: dict[str, Any] = {}
        # True se l'ultima lettura giornaliera non ha letto tutte le pagine
        self.daily_incomplete = False

    @property
    def host(self) -> str:
        return self._host

    # ------------------------------------------------------------------ HTTP

    async def _get_session(self) -> aiohttp.ClientSession:
        """Ottiene o crea la sessione HTTP."""
        async with self._session_lock:
            if self._session is None or self._session.closed:
                # force_close: una connessione nuova per ogni richiesta. L'ESP8266
                # chiude le connessioni keep-alive in modo imprevedibile e riusarle
                # causa errori sporadici (ServerDisconnectedError).
                connector = aiohttp.TCPConnector(force_close=True, limit=1)
                timeout = aiohttp.ClientTimeout(
                    total=REQUEST_TIMEOUT, sock_connect=CONNECT_TIMEOUT
                )
                self._session = aiohttp.ClientSession(
                    connector=connector,
                    timeout=timeout,
                    headers={"Connection": "close"},
                )
            return self._session

    async def close(self) -> None:
        """Chiude la sessione (chiamato in unload e se il setup fallisce)."""
        async with self._session_lock:
            if self._session and not self._session.closed:
                await self._session.close()
            self._session = None

    async def _request(self, url: str | URL) -> str:
        """Esegue una GET serializzata e distanziata dalle precedenti."""
        session = await self._get_session()
        async with self._request_lock:
            wait = self._last_request + REQUEST_PAUSE - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                async with session.get(url) as resp:
                    resp.raise_for_status()
                    # errors="replace": un carattere non valido non deve far
                    # perdere l'intera pagina
                    return await resp.text(errors="replace")
            finally:
                self._last_request = time.monotonic()

    async def _get_page(self, pin: str) -> str:
        """GET di una pagina dati, con rilevamento del portale wifi e recupero."""
        url = f"http://{self._host}/?pin={pin}"
        html = await self._request(url)

        if not _is_config_portal(html):
            return html

        _LOGGER.warning(
            "Kalkotronic %s sta rispondendo con la pagina di configurazione wifi",
            self._host,
        )
        await self._recover_wifi()

        html = await self._request(url)
        if _is_config_portal(html):
            raise UpdateFailed(
                f"{self._host} risponde ancora con la pagina di configurazione wifi"
            )
        return html

    async def _recover_wifi(self) -> None:
        """Reinvia SSID, password e rete all'ESP (equivale a cliccare Salva)."""
        if not (self._ssid and self._password and self._gateway):
            raise UpdateFailed(
                "Pagina di configurazione wifi rilevata ma parametri wifi non "
                "configurati nell'integrazione (Impostazioni > Configura)"
            )

        async with self._recovery_lock:
            # Se il recupero è già stato tentato da poco, non ripeterlo
            if time.monotonic() - self._last_recovery < RECOVERY_COOLDOWN:
                return
            self._last_recovery = time.monotonic()

            # Valori di riserva della v0.4, usati se il form non è leggibile
            params: dict[str, str] = {
                "server": "",
                "port": "8080",
                "blynk": BLYNK_TOKEN,
            }
            # I campi aggiuntivi del form (server, porta, token...) vengono
            # reinviati con i valori che l'ESP ha già salvato, così il
            # salvataggio non cambia nulla oltre alla rete
            form = await self._read_wifi_form()
            params.update(
                {k: v for k, v in form.items() if k not in MANAGED_FIELDS}
            )
            # Gateway e subnet: quelli già compilati nel form, altrimenti
            # quelli impostati nell'integrazione
            for field, configured in (("gw", self._gateway), ("sn", self._subnet)):
                if not params.get(field):
                    params[field] = configured
            params.update({"s": self._ssid, "p": self._password, "ip": self._host})
            # SSID e password per primi, come nel form originale
            ordered = {key: params[key] for key in ("s", "p")}
            ordered.update({k: v for k, v in params.items() if k not in ordered})
            query = urlencode(ordered)
            # encoded=True evita la doppia codifica da parte di aiohttp
            url = URL(f"http://{self._host}/wifisave?{query}", encoded=True)

            try:
                await self._request(url)
            except Exception as err:  # noqa: BLE001 - l'ESP chiude la connessione mentre si riavvia
                _LOGGER.debug("Risposta wifisave da %s: %s", self._host, err)

            _LOGGER.warning(
                "Parametri wifi reinviati a %s, attendo il riavvio", self._host
            )
            await asyncio.sleep(REBOOT_WAIT)

    async def _read_wifi_form(self) -> dict[str, str]:
        """Campi e valori attuali del form wifi del portale ({} se non leggibile)."""
        for path in PORTAL_FORM_PATHS:
            try:
                html = await self._request(f"http://{self._host}/{path}")
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Form /%s di %s non leggibile: %s", path, self._host, err)
                continue
            if "wifisave" not in html.lower():
                continue
            fields = _parse_form_fields(html)
            if fields:
                _LOGGER.debug(
                    "Campi del form wifi di %s: %s", self._host, sorted(fields)
                )
                return fields
        _LOGGER.debug(
            "Form wifi di %s non leggibile, uso i campi predefiniti", self._host
        )
        return {}

    # --------------------------------------------------------------- comandi

    async def snooze_maintenance_alarm(self) -> None:
        """Rinvia di 7 giorni l'allarme manutenzione (pulsante della pagina ResAll).

        Non azzera i contatori degli allarmi temperatura e fusibile. Dopo 180
        giorni di ritardo l'impianto si blocca comunque.
        """
        await self._request(URL(f"http://{self._host}/?pin=ResAllSET+", encoded=True))

    async def sync_datetime(self, now: Callable[[], datetime]) -> SyncResult:
        """Imposta l'orario e lo verifica rileggendo "Ora e data KT" dalla Home.

        A volte la centralina registra una data errata (ad esempio un anno nel
        2020) e va in protezione: se la rilettura non coincide con l'ora di
        Home Assistant l'impostazione viene ripetuta, fino a SYNC_ATTEMPTS
        volte. now() restituisce l'ora nel fuso di Home Assistant.
        """
        seen: datetime | None = None
        for attempt in range(1, SYNC_ATTEMPTS + 1):
            if attempt > 1:
                await asyncio.sleep(SYNC_RETRY_DELAY)
            try:
                await self.set_datetime(now())
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Tentativo %d/%d: impostazione orario su %s non riuscita (%s)",
                    attempt, SYNC_ATTEMPTS, self._host, err,
                )
                continue
            await asyncio.sleep(SYNC_VERIFY_DELAY)
            try:
                seen = await self.read_device_datetime()
            except _DatetimeNotFound:
                _LOGGER.warning(
                    "Orario impostato su %s ma non verificabile: \"Ora e data KT\" "
                    "non trovato nella Home",
                    self._host,
                )
                return SyncResult(None, attempt, None)
            except Exception as err:  # noqa: BLE001
                seen = None
                _LOGGER.warning(
                    "Tentativo %d/%d: orario di %s non rileggibile (%s)",
                    attempt, SYNC_ATTEMPTS, self._host, err,
                )
            else:
                expected = now().replace(tzinfo=None)
                if abs((seen - expected).total_seconds()) <= SYNC_TOLERANCE:
                    if attempt > 1:
                        _LOGGER.warning(
                            "Orario di %s corretto al tentativo %d", self._host, attempt
                        )
                    return SyncResult(True, attempt, seen)
                _LOGGER.warning(
                    "Tentativo %d/%d: %s segna %s invece di %s",
                    attempt, SYNC_ATTEMPTS, self._host,
                    seen.strftime("%d.%m.%Y %H:%M"), expected.strftime("%d.%m.%Y %H:%M"),
                )
        return SyncResult(False, SYNC_ATTEMPTS, seen)

    async def read_device_datetime(self) -> datetime:
        """Legge "Ora e data KT" dalla Home (che aggiorna anche System Problem)."""
        html = await self._get_page(PAGE_HOME)
        try:
            values = _parse_home_status(html)
        except ValueError:
            pass
        else:
            stamp = time.monotonic()
            self._page_read[PAGE_HOME] = stamp
            for key, value in values.items():
                self._cache[key] = (value, stamp, PAGE_HOME)
        moment = _parse_device_datetime(html)
        if moment is None:
            _LOGGER.debug("Home di %s senza orario riconoscibile: %.500s", self._host, html)
            raise _DatetimeNotFound
        return moment

    def force_page(self, page: str) -> None:
        """Fa rileggere la pagina al prossimo ciclo, anche a intervallo non scaduto."""
        self._page_read.pop(page, None)

    async def set_datetime(self, moment: datetime) -> None:
        """Imposta data e ora sul dispositivo (non supporta NTP)."""
        # quote_plus produce ad es. 13.04.2026+21%3A00; encoded=True impedisce
        # ad aiohttp di ricodificare %3A in %253A
        value = quote_plus(moment.strftime("%d.%m.%Y %H:%M"))
        await self._request(
            URL(f"http://{self._host}/?Mia_Data_ora={value}", encoded=True)
        )

    # ---------------------------------------------------------------- letture

    async def fetch_fast_data(self) -> dict[str, Any]:
        """Pagina CaricaDatiImp: dati dell'impianto."""
        return _parse_fast_data(await self._get_page(PAGE_FAST))

    async def fetch_home_status(self) -> dict[str, Any]:
        """Home page: stato del sistema."""
        return _parse_home_status(await self._get_page(PAGE_HOME))

    async def fetch_energy_data(self) -> dict[str, Any]:
        """Pagina Consumielettrici: energia consumata."""
        return _parse_energy_data(await self._get_page(PAGE_ENERGY))

    async def fetch_daily_data(self) -> dict[str, Any]:
        """Dati giornalieri: TipoImpianto (modello, seriale, versioni) e ResAll
        (giorni alla riattivazione dell'allarme manutenzione).

        Le due pagine sono indipendenti: se una non risponde restano validi gli
        ultimi valori letti e daily_incomplete segnala al coordinator di
        ritentare. Fallisce solo se non c'è alcun dato, nemmeno precedente.
        """
        pages = (
            ("TipoImpianto", self._fetch_device_page),
            ("ResAll", self._fetch_snooze_page),
        )
        errors: list[str] = []
        for name, fetch in pages:
            try:
                values = await self._fetch_with_retry(fetch)
            except Exception as err:  # noqa: BLE001
                errors.append(f"{name}: {err}")
                continue
            self._daily_cache.update(
                {key: value for key, value in values.items() if value is not None}
            )

        self.daily_incomplete = bool(errors)
        if errors:
            _LOGGER.debug("Lettura giornaliera parziale da %s: %s", self._host, errors)
        if not self._daily_cache:
            raise UpdateFailed(f"Lettura giornaliera da {self._host} fallita: {errors}")
        return dict(self._daily_cache)

    async def _fetch_device_page(self) -> dict[str, Any]:
        return _parse_daily_data(await self._get_page("TipoImpianto"))

    async def _fetch_snooze_page(self) -> dict[str, Any]:
        return _parse_snooze_data(await self._get_page("ResAll"))

    async def _fetch_with_retry(
        self, fetch: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        """Esegue un fetch con nuovi tentativi (la pausa la gestisce _request)."""
        for attempt in range(REQUEST_RETRIES + 1):
            try:
                return await fetch()
            except UpdateFailed:
                # Portale wifi: il recupero è già stato tentato, ripetere non serve
                raise
            except Exception as err:
                if attempt == REQUEST_RETRIES:
                    raise
                _LOGGER.debug(
                    "Tentativo %d fallito su %s (%s), riprovo",
                    attempt + 1,
                    self._host,
                    err,
                )
        raise UpdateFailed("Nessun tentativo eseguito")  # non raggiungibile

    def _page_due(self, page: str, now: float) -> bool:
        """True se la pagina va riletta (mai letta o intervallo scaduto)."""
        last = self._page_read.get(page)
        return last is None or now - last >= self._intervals[page]

    async def fetch_all_fast(self) -> dict[str, Any]:
        """Lettura dei dati frequenti a più livelli.

        CaricaDatiImp (temperatura, allarmi, messaggio di stato) viene letta a
        ogni ciclo. Home (System Problem) e Consumielettrici (energia) solo
        quando il loro intervallo è scaduto, oppure, per la Home, subito dopo
        un cambiamento di stato o degli allarmi. Le pagine vengono lette una
        alla volta. Se una pagina o un singolo campo non arrivano, resta
        valido l'ultimo valore letto per la tenuta prevista dalla pagina: gli
        errori sporadici dell'ESP non portano i sensori a "sconosciuto" e non
        sporcano lo storico.
        """
        now = time.monotonic()
        before = {key: self._cache[key][0] for key in HOME_TRIGGERS if key in self._cache}

        pages: list[tuple[str, Callable[[], Awaitable[dict[str, Any]]]]] = [
            (PAGE_FAST, self.fetch_fast_data)
        ]
        errors: list[str] = []

        async def read(name: str, fetch: Callable[[], Awaitable[dict[str, Any]]]) -> None:
            try:
                values = await self._fetch_with_retry(fetch)
            except Exception as err:  # noqa: BLE001
                errors.append(f"{name}: {err}")
                self._note_failure(name, err)
                return
            self._note_success(name)
            stamp = time.monotonic()
            self._page_read[name] = stamp
            for key, value in values.items():
                if value is not None:
                    self._cache[key] = (value, stamp, name)

        await read(*pages[0])

        after = {key: self._cache[key][0] for key in HOME_TRIGGERS if key in self._cache}
        home_due = self._page_due(PAGE_HOME, now)
        if not home_due and after and after != before:
            _LOGGER.debug(
                "Stato o allarmi cambiati su %s, rileggo subito la Home", self._host
            )
            home_due = True
        if home_due:
            await read(PAGE_HOME, self.fetch_home_status)
        if self._page_due(PAGE_ENERGY, now):
            await read(PAGE_ENERGY, self.fetch_energy_data)

        now = time.monotonic()
        data = {
            key: value
            for key, (value, stamp, page) in self._cache.items()
            if now - stamp <= self._stale[page]
        }

        # Nessun dato fresco né recente: le entità devono risultare non disponibili
        if not data:
            raise UpdateFailed(f"Nessun dato valido da {self._host}: {errors}")
        if errors:
            _LOGGER.debug(
                "Lettura parziale da %s, mantenuti gli ultimi valori validi: %s",
                self._host,
                errors,
            )
        return data

    def _note_failure(self, page: str, err: Exception) -> None:
        count = self._failures.get(page, 0) + 1
        self._failures[page] = count
        if count == FAILURE_LOG_THRESHOLD:
            _LOGGER.warning(
                "Pagina %s di %s non letta da %d cicli consecutivi: %s",
                page,
                self._host,
                count,
                err,
            )
        else:
            _LOGGER.debug("Pagina %s di %s non letta: %s", page, self._host, err)

    def _note_success(self, page: str) -> None:
        if self._failures.get(page, 0) >= FAILURE_LOG_THRESHOLD:
            _LOGGER.info("Pagina %s di %s di nuovo leggibile", page, self._host)
        self._failures[page] = 0


# ---------------------------------------------------------------------- parser


def _is_config_portal(html: str) -> bool:
    low = html.lower()
    return any(marker in low for marker in PORTAL_MARKERS)


_INPUT_TAG = re.compile(r"<input\b([^>]*)>", re.IGNORECASE)
_ATTRIBUTE = re.compile(
    r"""([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))"""
)


def _parse_form_fields(html: str) -> dict[str, str]:
    """Nome e valore degli <input> di un form (checkbox e pulsanti esclusi)."""
    fields: dict[str, str] = {}
    for tag in _INPUT_TAG.finditer(html):
        attrs = {
            m.group(1).lower(): html_lib.unescape(
                next(g for g in m.groups()[1:] if g is not None)
            )
            for m in _ATTRIBUTE.finditer(tag.group(1))
        }
        name = attrs.get("name") or attrs.get("id")
        if not name or attrs.get("type", "").lower() in (
            "checkbox", "radio", "submit", "button", "reset"
        ):
            continue
        fields[name] = attrs.get("value", "")
    return fields


def _find(pattern: str, html: str) -> str | None:
    """Cerca un pattern nell'HTML e restituisce il primo gruppo."""
    match = re.search(pattern, html, re.IGNORECASE | re.DOTALL)
    return match.group(1).strip() if match else None


def _to_int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _to_float(value: str | None) -> float | None:
    try:
        return float(value.replace(",", ".")) if value is not None else None
    except ValueError:
        return None


def _to_text(value: str | None) -> str | None:
    if value is None:
        return None
    text = " ".join(html_lib.unescape(value).split())
    return text or None


def _parse_fast_data(html: str) -> dict[str, Any]:
    data = {
        "temperature": _to_float(
            _find(r"Temperatura impianto:\s*(?:<[^>]+>\s*)*([\d.]+)", html)
        ),
        "efficiency": _to_int(
            _find(r"Efficienza stimata:\s*(?:<[^>]+>\s*)*(\d+)", html)
        ),
        "working_days": _to_int(_find(r"totale di\s+(\d+)\s+giorni", html)),
        "maintenance_days_left": _to_int(
            _find(r"Giorni mancanti prima della revisione:\s*(\d+)", html)
        ),
        "maintenance_delay": _to_int(
            _find(r"Giorni di ritardo revisione fasce:\s*(\d+)", html)
        ),
        "temp_alarms": _to_int(_find(r"Allarmi Temperatura:\s*(\d+)", html)),
        "fuse_alarms": _to_int(_find(r"Allarmi Fusibile:\s*(\d+)", html)),
        "status_message": _to_text(_find(r"MESSAGGIO CARD:\s*([^<]+)", html)),
    }
    # Pagina troncata o diversa dal previsto: è una lettura fallita
    if all(value is None for value in data.values()):
        raise ValueError("nessun dato trovato in CaricaDatiImp (risposta incompleta)")
    return data


def _parse_daily_data(html: str) -> dict[str, Any]:
    data = {
        "model": _to_text(_find(r"Modello:\s*([^<]+)", html)),
        "serial": _to_text(_find(r"Codice Seriale:\s*([^<]+)", html)),
        "sw_version": _to_text(_find(r"V\.Software Scheda:\s*([^<]+)", html)),
        "wifi_version": _to_text(
            _find(r"Versione\s*KT\s*WiFi\s*V\s*([0-9.]+)", html)
        ),
    }
    if all(value is None for value in data.values()):
        raise ValueError("nessun dato trovato in TipoImpianto (risposta incompleta)")
    return data


def _parse_snooze_data(html: str) -> dict[str, Any]:
    # "L'allarme si riattiverà tra: N giorni" (pattern tollerante sugli accenti)
    days = _to_int(_find(r"si\s+riattiver\S*\s+tra:\s*(\d+)", html))
    if days is None:
        raise ValueError("giorni alla riattivazione non trovati in ResAll")
    return {"maintenance_snooze_days": days}


class _DatetimeNotFound(Exception):
    """La pagina non contiene un orario riconoscibile."""


_DATE = r"(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})"
_TIME = r"(\d{1,2}):(\d{2})(?::(\d{2}))?"


def _parse_device_datetime(html: str) -> datetime | None:
    """Data e ora del dispositivo dalla riga "Ora e data KT" della Home.

    Accetta data gg.mm.aaaa (anche con / o -, anno a 2 o 4 cifre) e ora hh:mm
    o hh:mm:ss, in qualunque ordine e con tag HTML in mezzo. Se l'etichetta non
    c'è, usa l'unica coppia data/ora presente nella pagina, se è una sola.
    """
    text = " ".join(re.sub(r"<[^>]+>", " ", html_lib.unescape(html)).split())
    label = re.search(r"ora\s+e\s+data\s+kt", text, re.IGNORECASE)
    if label:
        window = text[label.end(): label.end() + 80]
        date = re.search(_DATE, window)
        clock = re.search(_TIME, window)
    else:
        dates = re.findall(_DATE, text)
        clocks = re.findall(_TIME, text)
        if len(dates) != 1 or len(clocks) != 1:
            return None
        date = re.search(_DATE, text)
        clock = re.search(_TIME, text)
    if not date or not clock:
        return None
    day, month, year = (int(group) for group in date.groups())
    if year < 100:
        year += 2000
    hour, minute = int(clock.group(1)), int(clock.group(2))
    second = int(clock.group(3) or 0)
    try:
        return datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def _parse_home_status(html: str) -> dict[str, Any]:
    color = _find(r"background-color:\s*(#[0-9A-Fa-f]{6});\s*border-radius:\s*50%", html)
    if color is None:
        raise ValueError("colore di stato non trovato nella Home (risposta incompleta)")
    return {
        "system_problem": color.upper() != "#00FF00",
        "status_color": color,
    }


def _parse_energy_data(html: str) -> dict[str, Any]:
    value = _to_float(
        _find(r"Watt consumati dall'inizio del periodo sono:\s*([\d,]+)\s*Kwh", html)
    )
    if value is None:
        raise ValueError("valore energia non trovato (risposta incompleta)")
    return {"energy": value}
