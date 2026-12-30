"""Test dell'integrazione su un'istanza Home Assistant reale."""
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry, async_fire_time_changed,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.kalkotronic import coordinator as coord_mod
from custom_components.kalkotronic.const import DOMAIN

HOST = "192.168.1.50"
PAGES = {
    "CaricaDatiImp": "Temperatura impianto: <b>21.5</b> Efficienza stimata: <b>87</b>"
        " lavoro per un totale di 120 giorni. Giorni mancanti prima della revisione: 30"
        " Giorni di ritardo revisione fasce: 0 Allarmi Temperatura: 2"
        " Allarmi Fusibile: 0 <p>MESSAGGIO CARD: Tutto OK</p>",
    "Home": '<div style="background-color: #00FF00; border-radius: 50%"></div>',
    "Consumielettrici": "Watt consumati dall'inizio del periodo sono: 12,5 Kwh",
    "TipoImpianto": "Modello: KT100<br>Codice Seriale: ABC123<br>"
        "V.Software Scheda: 3.2<br>Versione KT WiFi V 1.4",
    "ResAll": "<p> L'allarme si riattiverà tra: 0 giorni</p>"
        '<p><a href="?pin=ResAllSET+"><button>RESET ALLARME MANUTENZIONE</button></a></p>',
}


FIXTURES = Path(__file__).parent / "fixtures"
PORTAL_ROOT = (FIXTURES / "portal_root.html").read_text()
PORTAL_WIFI = (FIXTURES / "portal_wifi.html").read_text()
# Home reale: "Ora e data KT:>30.12.2026 22:11"
HOME_REAL = (FIXTURES / "home.html").read_text()


class FakeEsp:
    def __init__(self):
        self.fail = set()
        self.calls = []
        # True = l'ESP serve il portale WiFiManager per qualunque URL
        self.portal = False
        # Pagine del portale non disponibili (es. {"0wifi"})
        self.portal_missing = set()
        # Orologio della centralina (None = la Home non mostra l'orario)
        self.clock = None
        # Prossime impostazioni dell'orario registrate con l'anno 2020
        self.bad_sets = 0
        # False = la Home non contiene "Ora e data KT"
        self.show_clock = True

    async def request(self, client, url):
        url = str(url)
        self.calls.append(url)
        if "Mia_Data_ora=" in url:
            from urllib.parse import unquote_plus
            value = unquote_plus(url.split("Mia_Data_ora=")[-1])
            if self.bad_sets > 0:
                self.bad_sets -= 1
                value = value[:6] + "2020" + value[10:]
            self.clock = value
            return "OK"
        if self.clock is not None and self.show_clock and url.endswith("pin=Home"):
            if "Home" in self.fail:
                raise TimeoutError("timeout Home")
            return HOME_REAL.replace("30.12.2026 22:11", self.clock)
        if self.portal:
            path = url.split("/", 3)[-1].split("?")[0]
            if path == "wifisave":
                self.portal = False
                return "Credentials Saved"
            if path in ("0wifi", "wifi"):
                if path in self.portal_missing:
                    raise TimeoutError(f"404 /{path}")
                return PORTAL_WIFI
            return PORTAL_ROOT
        pin_now = url.split("pin=")[-1] if "pin=" in url else None
        for pin, html in PAGES.items():
            if pin_now == pin:
                if pin in self.fail:
                    raise TimeoutError(f"timeout {pin}")
                return html
        return "OK"


@pytest.fixture
def esp():
    fake = FakeEsp()
    async def _req(self, url):
        return await fake.request(self, url)
    with patch("custom_components.kalkotronic.client.KalkotronicClient._request", _req), \
         patch("custom_components.kalkotronic.client.REQUEST_PAUSE", 0), \
         patch("custom_components.kalkotronic.client.REBOOT_WAIT", 0), \
         patch("custom_components.kalkotronic.client.SYNC_VERIFY_DELAY", 0), \
         patch("custom_components.kalkotronic.client.SYNC_RETRY_DELAY", 0):
        yield fake


@pytest.fixture
def timer_tracker():
    """Conta i trigger notturni attivi."""
    active = set()
    real = coord_mod.async_track_time_change
    def tracked(*args, **kwargs):
        unsub = real(*args, **kwargs)
        token = object(); active.add(token)
        def _unsub():
            active.discard(token); unsub()
        return _unsub
    with patch.object(coord_mod, "async_track_time_change", tracked):
        yield active


def _state(hass, platform, key):
    ent = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{HOST}_{key}")
    return hass.states.get(ent)


async def _setup(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=HOST, data={"host": HOST})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_e_device(hass, esp):
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert _state(hass, "sensor", "temperature").state == "21.5"
    assert _state(hass, "sensor", "status_message").state == "Tutto OK"
    assert _state(hass, "sensor", "energy").state == "12.5"
    assert _state(hass, "binary_sensor", "system_problem").state == "off"
    dev = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, HOST)})
    assert (dev.model, dev.serial_number, dev.sw_version) == ("KT100", "ABC123", "3.2")
    assert _state(hass, "sensor", "maintenance_snooze_days").state == "0"


async def test_errore_parziale_mantiene_valore(hass, esp):
    await _setup(hass)
    esp.fail = {"CaricaDatiImp", "Home"}
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
    await hass.async_block_till_done()
    assert _state(hass, "sensor", "status_message").state == "Tutto OK"
    assert _state(hass, "binary_sensor", "system_problem").state == "off"


async def test_valore_scaduto_diventa_non_disponibile(hass, esp):
    await _setup(hass)
    esp.fail = {"CaricaDatiImp"}
    with patch("custom_components.kalkotronic.client.time.monotonic",
               return_value=10**9):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
        await hass.async_block_till_done()
    assert _state(hass, "sensor", "status_message").state == "unavailable"
    assert _state(hass, "sensor", "energy").state == "12.5"


async def test_giornaliero_parziale_mantiene_e_ritenta(hass, esp):
    await _setup(hass)
    esp.fail = {"ResAll"}
    PAGES["TipoImpianto"] = PAGES["TipoImpianto"].replace("3.2", "3.3")
    try:
        # Prossime 00:01 nel fuso di Home Assistant
        nightly = (dt_util.now() + timedelta(days=1)).replace(
            hour=0, minute=1, second=0, microsecond=0
        )
        async_fire_time_changed(hass, nightly)
        await hass.async_block_till_done()
    finally:
        PAGES["TipoImpianto"] = PAGES["TipoImpianto"].replace("3.3", "3.2")
    # Il rinvio resta all'ultimo valore valido, la versione si aggiorna
    assert _state(hass, "sensor", "maintenance_snooze_days").state == "0"
    dev = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, HOST)})
    assert dev.sw_version == "3.3"


def _pages(esp, since=0):
    return [c.split("pin=")[-1] for c in esp.calls[since:] if "pin=" in c]


async def test_polling_a_livelli(hass, esp):
    """CaricaDatiImp a ogni ciclo; Home ed energia solo a intervallo scaduto."""
    await _setup(hass)
    assert {"CaricaDatiImp", "Home", "Consumielettrici"} <= set(_pages(esp))
    n = len(esp.calls)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
    await hass.async_block_till_done()
    assert _pages(esp, n) == ["CaricaDatiImp"]
    # Energia e System Problem restano disponibili oltre i 10 minuti
    assert _state(hass, "sensor", "energy").state == "12.5"
    assert _state(hass, "binary_sensor", "system_problem").state == "off"


async def test_home_riletta_se_cambia_lo_stato(hass, esp):
    await _setup(hass)
    n = len(esp.calls)
    PAGES["CaricaDatiImp"] = PAGES["CaricaDatiImp"].replace("Tutto OK", "ALLARME")
    PAGES["Home"] = PAGES["Home"].replace("#00FF00", "#FF0000")
    try:
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
        await hass.async_block_till_done()
    finally:
        PAGES["CaricaDatiImp"] = PAGES["CaricaDatiImp"].replace("ALLARME", "Tutto OK")
        PAGES["Home"] = PAGES["Home"].replace("#FF0000", "#00FF00")
    assert _pages(esp, n) == ["CaricaDatiImp", "Home"]
    assert _state(hass, "sensor", "status_message").state == "ALLARME"
    assert _state(hass, "binary_sensor", "system_problem").state == "on"


async def test_intervalli_da_opzioni(hass, esp):
    """Con home_interval = fast_interval la Home si legge a ogni ciclo."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=HOST, data={"host": HOST},
                            options={"fast_interval": 1, "home_interval": 1,
                                     "energy_interval": 5})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    n = len(esp.calls)
    # Gli intervalli delle pagine si misurano con time.monotonic: lo faccio avanzare
    import time as real_time
    with patch("custom_components.kalkotronic.client.time.monotonic",
               return_value=real_time.monotonic() + 70):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=70))
        await hass.async_block_till_done()
    assert _pages(esp, n) == ["CaricaDatiImp", "Home"]


async def test_setup_ok_senza_tipoimpianto(hass, esp):
    esp.fail = {"TipoImpianto"}
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert _state(hass, "sensor", "temperature").state == "21.5"


async def test_reload_non_duplica_trigger(hass, esp, timer_tracker):
    entry = await _setup(hass)
    assert len(timer_tracker) == 1
    for _ in range(3):
        hass.config_entries.async_update_entry(entry, options={"wifi_ssid": "x"})
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert len(timer_tracker) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert len(timer_tracker) == 0


async def test_pulsante_e_servizio(hass, esp):
    await hass.config.async_set_time_zone("Europe/Rome")
    await _setup(hass)
    reg = er.async_get(hass)
    ent = reg.async_get_entity_id("button", DOMAIN, f"{HOST}_reset_alarms")
    assert reg.async_get(ent).entity_category == "config"
    assert hass.states.get(ent).attributes["icon"] == "mdi:wrench-clock"
    PAGES["ResAll"] = PAGES["ResAll"].replace("tra: 0", "tra: 7")
    try:
        await hass.services.async_call("button", "press", {"entity_id": ent}, blocking=True)
        await hass.async_block_till_done()
    finally:
        PAGES["ResAll"] = PAGES["ResAll"].replace("tra: 7", "tra: 0")
    assert "http://192.168.1.50/?pin=ResAllSET+" in esp.calls
    # Dopo il rinvio viene riletta la pagina ResAll
    assert esp.calls.index("http://192.168.1.50/?pin=ResAllSET+") < len(esp.calls) - 1
    assert _state(hass, "sensor", "maintenance_snooze_days").state == "7"
    await hass.services.async_call(DOMAIN, "update_datetime", {}, blocking=True)
    sent = [c for c in esp.calls if "Mia_Data_ora=" in c][-1]
    expected = dt_util.now().strftime("%d.%m.%Y+%H")
    assert expected in sent


async def test_config_flow(hass, esp):
    from homeassistant import config_entries
    with patch("custom_components.kalkotronic.config_flow._test_connection", return_value=True):
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {"host": "300.1.1.1"})
        assert r["errors"] == {"host": "invalid_ip"}
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {"host": HOST, "wifi_ssid": "casa"})
        assert r["errors"] == {"base": "incomplete_wifi"}
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {
            "host": HOST, "wifi_ssid": "casa", "wifi_password": "pw", "gateway": "192.168.1.1"})
        assert r["type"] == "create_entry"
        assert r["data"]["subnet"] == "255.255.255.0"
    await hass.async_block_till_done()


async def test_options_flow(hass, esp):
    entry = await _setup(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"gateway": "abc"})
    assert r["errors"] == {"gateway": "invalid_gateway"}
    r = await hass.config_entries.options.async_configure(r["flow_id"], {
        "wifi_ssid": "casa", "wifi_password": "pw", "gateway": "192.168.1.1",
        "fast_interval": 5, "home_interval": 3, "energy_interval": 60})
    assert r["type"] == "create_entry"
    # La Home non può essere letta più spesso del ciclo base
    assert (r["data"]["fast_interval"], r["data"]["home_interval"]) == (5, 5)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


WIFI_OPTIONS = {"wifi_ssid": "Riva-IoT", "wifi_password": "segreta&1",
                "gateway": "192.168.1.254", "subnet": "255.255.255.0"}


async def _setup_wifi(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=HOST, data={"host": HOST},
                            options=WIFI_OPTIONS)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _wifisave(esp):
    sent = [c for c in esp.calls if "/wifisave?" in c]
    assert len(sent) == 1
    return {k: v[0] for k, v in parse_qs(urlsplit(sent[0]).query,
                                          keep_blank_values=True).items()}


async def test_portale_dopo_crash_viene_riconfigurato(hass, esp):
    """Pagina principale WiFiManager (KT_config_AP) su qualunque URL: recupero."""
    await _setup_wifi(hass)
    esp.portal = True
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
    await hass.async_block_till_done()
    sent = _wifisave(esp)
    assert sent == {"s": "Riva-IoT", "p": "segreta&1", "server": "",
                    "port": "8080", "blynk": "YOUR_BLYNK_TOKEN",
                    "ip": HOST, "gw": "192.168.190.254", "sn": "255.255.255.0"}
    # Form letto senza scansione, poi salvataggio, poi dati di nuovo validi
    assert any(c.endswith("/0wifi") for c in esp.calls)
    assert not esp.portal
    assert _state(hass, "sensor", "temperature").state == "21.5"


async def test_portale_senza_0wifi_usa_wifi(hass, esp):
    await _setup_wifi(hass)
    esp.portal = True
    esp.portal_missing = {"0wifi"}
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
    await hass.async_block_till_done()
    assert any(c.endswith("/wifi") for c in esp.calls)
    assert _wifisave(esp)["blynk"] == "YOUR_BLYNK_TOKEN"


async def test_portale_form_illeggibile_usa_valori_predefiniti(hass, esp):
    await _setup_wifi(hass)
    esp.portal = True
    esp.portal_missing = {"0wifi", "wifi"}
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
    await hass.async_block_till_done()
    sent = _wifisave(esp)
    assert (sent["port"], sent["blynk"], sent["ip"]) == ("8080", "YOUR_BLYNK_TOKEN", HOST)
    # Senza form valgono gateway e subnet dell'integrazione
    assert (sent["gw"], sent["sn"]) == ("192.168.1.254", "255.255.255.0")


async def test_portale_senza_parametri_wifi_non_salva(hass, esp):
    await _setup(hass)
    esp.portal = True
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
    await hass.async_block_till_done()
    assert not [c for c in esp.calls if "wifisave" in c]
    assert esp.portal


async def _sync(hass):
    return await hass.services.async_call(
        DOMAIN, "update_datetime", {}, blocking=True, return_response=True
    )


async def test_orario_verificato_al_primo_tentativo(hass, esp):
    await hass.config.async_set_time_zone("Europe/Rome")
    await _setup(hass)
    esp.clock = "01.01.2020 00:00"
    result = await _sync(hass)
    dev = result["devices"][0]
    assert (dev["verified"], dev["attempts"]) == (True, 1)
    assert len([c for c in esp.calls if "Mia_Data_ora=" in c]) == 1
    assert dev["device_datetime"].startswith(dt_util.now().strftime("%Y-%m-%dT%H"))


async def test_orario_errato_viene_ripetuto(hass, esp):
    """La centralina registra il 2020: la verifica lo rileva e ripete."""
    await hass.config.async_set_time_zone("Europe/Rome")
    await _setup(hass)
    esp.clock = "01.01.2020 00:00"
    esp.bad_sets = 1
    result = await _sync(hass)
    dev = result["devices"][0]
    assert (dev["verified"], dev["attempts"]) == (True, 2)
    assert len([c for c in esp.calls if "Mia_Data_ora=" in c]) == 2
    assert esp.clock[6:10] == dt_util.now().strftime("%Y")


async def test_orario_sempre_errato_segnala_errore(hass, esp):
    from homeassistant.exceptions import HomeAssistantError
    await _setup(hass)
    esp.clock = "01.01.2020 00:00"
    esp.bad_sets = 99
    with pytest.raises(HomeAssistantError, match="non confermato dopo 3 tentativi"):
        await hass.services.async_call(DOMAIN, "update_datetime", {}, blocking=True)
    assert len([c for c in esp.calls if "Mia_Data_ora=" in c]) == 3


async def test_orario_home_non_leggibile_ripete(hass, esp):
    await _setup(hass)
    esp.clock = "01.01.2020 00:00"
    esp.fail = {"Home"}
    from homeassistant.exceptions import HomeAssistantError
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "update_datetime", {}, blocking=True)
    assert len([c for c in esp.calls if "Mia_Data_ora=" in c]) == 3


async def test_orario_non_verificabile_non_blocca(hass, esp):
    """Home senza "Ora e data KT": un solo invio, nessun errore."""
    await _setup(hass)
    esp.show_clock = False
    result = await _sync(hass)
    assert result["devices"][0]["verified"] is None
    assert len([c for c in esp.calls if "Mia_Data_ora=" in c]) == 1


def test_parser_home_reale():
    from custom_components.kalkotronic.client import (
        _parse_device_datetime, _parse_home_status,
    )
    moment = _parse_device_datetime(HOME_REAL)
    assert (moment.year, moment.month, moment.day, moment.hour, moment.minute) == (
        2026, 12, 30, 22, 11)
    assert _parse_home_status(HOME_REAL)["system_problem"] is False
    # Anno errato come quello visto sull'impianto
    wrong = _parse_device_datetime(HOME_REAL.replace("30.12.2026", "30.12.2020"))
    assert wrong.year == 2020


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<p>Ora e data KT: <b>30.12.2026 21:11</b></p>", (2026, 12, 30, 21, 11)),
        ("Ora e data KT:<br>21:11:05 30/12/2026", (2026, 12, 30, 21, 11)),
        ("<td>Ora e data KT</td><td>30-12-26 - 21:11</td>", (2026, 12, 30, 21, 11)),
        ("<p>Orologio: 01.01.2020 00:03</p>", (2020, 1, 1, 0, 3)),
        ("<p>Ora e data KT: --</p>", None),
        ("<p>nessun orario</p>", None),
    ],
)
def test_parser_orario(html, expected):
    from custom_components.kalkotronic.client import _parse_device_datetime
    moment = _parse_device_datetime(html)
    if expected is None:
        assert moment is None
    else:
        assert (moment.year, moment.month, moment.day, moment.hour, moment.minute) == expected
