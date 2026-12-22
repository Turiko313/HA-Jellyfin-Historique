"""Rapport privé avec historique local des films transcodés."""
import asyncio
import logging
from datetime import timedelta
from homeassistant.helpers.storage import Store
from homeassistant.helpers.event import async_track_time_interval, async_call_later
import re
from time import monotonic, time
from zoneinfo import ZoneInfo
import requests

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
import homeassistant.helpers.config_validation as cv

from .rapport import collect, encoding_jobs, live_rows, uid, moment, sync_archive

DOMAIN = "maison_jellyfin"
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)


def _jobs(api, zone, cache):
    try:
        files = api._get("System/Logs", {})
        settings = api.config.data
        url = settings["auth.server"].rstrip("/") + "/System/Logs/Log"
        headers = {"Authorization": 'MediaBrowser Token="' + settings["auth.token"] + '"'}
        deadline = monotonic()+12
        def read(name):
            if name in cache:
                return cache[name]
            if monotonic()>deadline:
                raise TimeoutError
            with requests.get(url, params={"name":name}, headers=headers, stream=True,
                              timeout=(3,6), allow_redirects=False) as response:
                if response.status_code != 200:
                    raise ValueError
                block = next(response.iter_content(32768)).decode("utf-8", "replace")
                # Conserver uniquement les paramètres de l'encodeur, jamais le chemin.
                codec = re.search(r" -codec:v:0 \w+", block)
                preset = re.search(r" -preset p[1-5]\b", block)
                if not codec:
                    raise ValueError
                if len(cache)>=150:
                    cache.pop(next(iter(cache)))
                cache[name] = codec[0] + (preset[0] if preset else "")
                return cache[name]
        return encoding_jobs(files,read,zone)
    except Exception:
        return None


def _read_live(api, zone, cache):
    sessions = api._get("Sessions", {})
    jobs = None
    if any((s.get("PlayState") or {}).get("PlayMethod")=="Transcode" for s in sessions):
        jobs = _jobs(api, zone, cache)
    if jobs:
        # Un ancien encodage du même titre ne suffit pas à identifier le palier actuel.
        events = api._get("System/ActivityLog/Entries", {"StartIndex":0, "Limit":250})["Items"]
        for session in sessions:
            media = session.get("NowPlayingItem") or {}
            key = uid(session.get("UserId"))
            item = uid(media.get("Id"))
            if not key or not item:
                continue
            start = max((moment(x.get("Date")) or 0 for x in events
                         if x.get("Type")=="VideoPlayback" and uid(x.get("UserId"))==key
                         and uid(x.get("ItemId"))==item), default=0)
            session["_start"] = start or None
    return live_rows(sessions, jobs, int(time()*1000))


def _read_session(api, zone, cache, archive=None):
    # Le coordinateur natif expose l'identifiant de DisplayPreferences.
    # Demander au serveur l'identifiant du compte de la session authentifiée.
    current = api._get("Users/Me", {})
    if not isinstance(current, dict) or not current.get("Id"):
        raise PermissionError
    return collect(api._get, current["Id"], _jobs(api, zone, cache), archive)


async def async_setup(hass, config):
    lock = asyncio.Lock()
    cache = {}
    zone = ZoneInfo(hass.config.time_zone)
    cached = None
    expires = 0.0
    source = None

    store = Store(hass, 1, "maison_jellyfin.transcodages", private=True, atomic_writes=True)
    history = None
    logger = logging.getLogger(__name__)

    async def read_archive(entry):
        nonlocal history
        if history is None:
            data = await store.async_load()
            if data is not None and not isinstance(data, dict):
                raise ValueError
            history = data or {}
        # Copie de travail indépendante, jamais modifiée après sauvegarde.
        return {key:dict(rows) for key,rows in history.get(entry.entry_id, {}).items()}

    async def save_archive(entry, films):
        nonlocal history, expires
        if films == history.get(entry.entry_id, {}):
            return
        updated = {**history, entry.entry_id:films}
        await store.async_save(updated)
        history = updated
        expires = 0.0

    def scan(api, films):
        package = _jobs(api, zone, cache)
        if package is None:
            raise RuntimeError
        sync_archive(api._get, package, films)

    async def refresh(now):
        if lock.locked():
            return
        async with lock:
            entries = [e for e in hass.config_entries.async_entries("jellyfin")
                       if e.state == ConfigEntryState.LOADED]
            if len(entries) != 1:
                return
            try:
                entry = entries[0]
                films = await read_archive(entry)
                await hass.async_add_executor_job(scan, entry.runtime_data.api_client.jellyfin, films)
                await save_archive(entry, films)
            except Exception:
                logger.warning("Collecte des transcodages indisponible, nouvel essai au prochain relevé")

    async_call_later(hass, 45, refresh)
    async_track_time_interval(hass, refresh, timedelta(minutes=30))

    @websocket_api.websocket_command({"type": "maison_jellyfin/rapport"})
    @websocket_api.require_admin
    @websocket_api.async_response
    async def report(hass, connection, msg):
        nonlocal cached, expires, source
        if not connection.user or not connection.user.is_admin:
            connection.send_error(msg["id"], "unauthorized", "Accès administrateur requis")
            return
        async with lock:
            entries = [e for e in hass.config_entries.async_entries("jellyfin")
                       if e.state == ConfigEntryState.LOADED]
            if len(entries) != 1:
                connection.send_error(msg["id"], "not_ready", "Connexion Jellyfin indisponible")
                return
            try:
                coordinator = entries[0].runtime_data
                if source is not coordinator or monotonic() >= expires:
                    api = coordinator.api_client.jellyfin
                    films = await read_archive(entries[0])
                    result = await hass.async_add_executor_job(_read_session, api, zone, cache, films)
                    await save_archive(entries[0], films)
                    cached = result
                    source = coordinator
                    expires = monotonic() + 120
            except PermissionError:
                connection.send_error(msg["id"], "forbidden", "Compte administrateur Jellyfin requis")
                return
            except Exception:
                # Ne jamais envoyer de corps HTTP ou d'exception contenant des données privées.
                connection.send_error(msg["id"], "unavailable", "Journal Jellyfin indisponible")
                return
            connection.send_result(msg["id"], cached)

    @websocket_api.websocket_command({"type": "maison_jellyfin/direct"})
    @websocket_api.require_admin
    @websocket_api.async_response
    async def direct(hass, connection, msg):
        async with lock:
            try:
                entry, = [e for e in hass.config_entries.async_entries("jellyfin")
                          if e.state == ConfigEntryState.LOADED]
                api = entry.runtime_data.api_client.jellyfin
                rows = await hass.async_add_executor_job(_read_live, api, zone, cache)
            except Exception:
                connection.send_error(msg["id"], "unavailable", "Sessions indisponibles")
                return
            connection.send_result(msg["id"], rows)

    websocket_api.async_register_command(hass, direct)
    websocket_api.async_register_command(hass, report)
    return True
