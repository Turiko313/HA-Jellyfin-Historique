"""Projection des données Jellyfin pour la vue administrateur, historique des films séparé."""
from datetime import datetime, timezone
import math
import re
import time

MAX_LOG = 20000
MAX_TITLES = 2400
ACTIONS = {"VideoPlayback", "AudioPlayback"}
LABELS = {
    "AuthenticationFailed": "Échec de connexion",
    "VideoPlayback": "Démarrage vidéo",
    "VideoPlaybackStopped": "Fin de lecture vidéo",
    "AudioPlayback": "Démarrage audio",
    "AudioPlaybackStopped": "Fin de lecture audio",
    "PluginInstallationFailed": "Échec d’installation d’une extension",
    "TaskFailed": "Échec d’une tâche du serveur",
    "PlaybackError": "Erreur de lecture",
    "VideoPlaybackError": "Erreur de lecture vidéo",
    "TranscodingError": "Erreur de transcodage",
}


def uid(value):
    v = str(value or "").lower().replace("-", "")
    return v if re.fullmatch(r"[a-f0-9]{32}", v) and int(v, 16) else ""


def moment(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000) if dt.year > 1970 else None
    except (ValueError, OverflowError, OSError):
        return None


def clean(value):
    return " ".join(str(value or "").split())[:160]


def title(item):
    result = {"title": clean(item.get("Name")) or "Sans titre"}
    if item.get("Type") == "Episode":
        flags = [prefix + str(item[k]).zfill(2) for prefix, k in
                 (("S","ParentIndexNumber"), ("E","IndexNumber")) if isinstance(item.get(k), int)]
        result["series"] = " · ".join(filter(None, (clean(item.get("SeriesName")), "".join(flags))))
    return result


def selection(request, user, resume):
    params = {"UserId": user, "EnableUserData": "true", "EnableImages": "false",
              "EnableTotalRecordCount": "true", "Limit": 80 if resume else 30}
    if resume:
        route = "UserItems/Resume"
        params["MediaTypes"] = "Video"
    else:
        route = "Items"
        params.update(Recursive="true", IncludeItemTypes="Movie,Episode", IsPlayed="true",
                      SortBy="DatePlayed", SortOrder="Descending")
    res = request(route, params)
    records = []
    for media in res["Items"]:
        data = media.get("UserData") or {}
        card = {**title(media), "at": moment(data.get("LastPlayedDate"))}
        if resume:
            progress = data.get("PlayedPercentage")
            if isinstance(progress, (int, float)) and math.isfinite(progress):
                card["percent"] = round(max(0, min(progress, 100)), 1)
        records.append(card)
    return {"total": int(res.get("TotalRecordCount", len(records))), "rows": records}


def collect(request, owner, jobs=None, archive=None):
    """Routes GET fixes. Ne jamais renvoyer les réponses brutes au navigateur."""
    people = request("Users", {})
    if not any(uid(owner) and uid(p.get("Id")) == uid(owner) and
               (p.get("Policy") or {}).get("IsAdministrator") is True for p in people):
        raise PermissionError
    users = {}
    for p in people:
        key = uid(p.get("Id"))
        if not key:
            continue
        users[key] = {"name": clean(p.get("Name")) or "Profil", "plays": [], "errors": [],
                      "disabled": bool((p.get("Policy") or {}).get("IsDisabled")),
                      "last": moment(p.get("LastActivityDate"))}
    starts = {}
    raw = request("System/ActivityLog/Entries", {"StartIndex": 0, "Limit": MAX_LOG})
    entries = raw["Items"]
    result = {"profiles": sorted(users.values(), key=lambda p:p["name"].casefold()),
              "server": [], "start": None, "partial": int(raw.get("TotalRecordCount", len(entries))) > len(entries),
              "metadataPartial": False, "version": 1}
    unknown = {"errors": result["server"]}
    titles = {}
    for row in entries:
        at = moment(row.get("Date"))
        if at is None:
            continue
        result["start"] = min(result["start"] or at, at)
        profile = users.get(uid(row.get("UserId")))
        kind = row.get("Type")
        severity = str(row.get("Severity", "")).lower()
        if severity in ("warning", "error", "critical", "fatal") or kind == "AuthenticationFailed":
            (profile or unknown)["errors"].append({
                "at": at, "title": LABELS.get(kind, "Événement du journal Jellyfin"),
                "warning": severity == "warning"})
        elif profile is not None and kind in ACTIONS:
            item = uid(row.get("ItemId"))
            event = {"at": at, "audio": kind == "AudioPlayback", "title": "Média indisponible"}
            profile["plays"].append(event)
            if item:
                if kind == "VideoPlayback":
                    starts.setdefault(item, []).append((at, uid(row.get("UserId"))))
                titles.setdefault(item, []).append(event)
    # Les noms du journal peuvent contenir des appareils ou des adresses réseau.
    # Résoudre les titres depuis la bibliothèque en ignorant les médias retirés.
    ids = list(titles)[:MAX_TITLES]
    result["metadataPartial"] = len(titles) > MAX_TITLES
    for offset in range(0, len(ids), 80):
        batch = ids[offset:offset+80]
        try:
            data = request("Items", {"Ids": ",".join(batch), "EnableImages": "false",
                            "EnableUserData": "false", "EnableTotalRecordCount": "false", "Limit": len(batch)})
            for media in data["Items"]:
                for event in titles.get(uid(media.get("Id")), ()):
                    event.update(title(media))
        except Exception:
            result["metadataPartial"] = True
            break
    for key, profile in users.items():
        profile["plays"].sort(key=lambda e:e["at"], reverse=True)
        for group in ("resume", "watched"):
            try:
                profile[group] = selection(request, key, group == "resume")
            except Exception:
                profile[group] = None
    if jobs is not None or archive is not None:
        attach_movies(request, users, starts, jobs or ([], True, ""), result, archive)
    result["at"] = int(time.time() * 1000)
    return result


FF_LOG = re.compile(r"FFmpeg\.Transcode-(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)_([0-9a-f]{32})_[0-9a-f]{8}\.log", re.I)


def encoding_jobs(files, read, zone):
    """N'extraire que la référence du média, le moment et le mode vidéo."""
    jobs = []
    matches = sorted((f["Name"] for f in files if FF_LOG.fullmatch(f.get("Name", ""))), reverse=True)
    incomplete = len(matches) > 120
    for name in matches[:120]:
        stamp, item = FF_LOG.fullmatch(name).groups()
        try:
            dt = datetime.strptime(stamp, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=zone)
            header = read(name)
            line = next(l for l in header.splitlines() if " -codec:v:0 " in l)
            codec = re.search(r" -codec:v:0 (\w+)", line)[1]
            tier = re.search(r" -preset p([1-5])\b", line) if codec.endswith("_nvenc") else None
            jobs.append((int(dt.timestamp()*1000), uid(item), "P"+tier[1] if tier else "", codec=="copy"))
        except Exception:
            incomplete = True
    days = [f["Name"][4:12] for f in files if re.fullmatch(r"log_\d{8}.*\.log", f.get("Name", ""))]
    return jobs, incomplete, min(days, default="")


def sync_archive(request, package, archive):
    """Collecte sans les listes personnelles ni le rapport complet."""
    if not package or not package[0]:
        return
    owner = uid(request("Users/Me", {}).get("Id"))
    users = {uid(p.get("Id")):p for p in request("Users", {}) if uid(p.get("Id"))}
    if not owner or (users.get(owner, {}).get("Policy") or {}).get("IsAdministrator") is not True:
        raise PermissionError
    starts = {}
    ids = {job[1] for job in package[0]}
    for row in request("System/ActivityLog/Entries", {"StartIndex":0,"Limit":MAX_LOG})["Items"]:
        item = uid(row.get("ItemId"))
        if item in ids and row.get("Type") == "VideoPlayback":
            at = moment(row.get("Date"))
            if at is not None:
                starts.setdefault(item, []).append((at, uid(row.get("UserId"))))
    attach_movies(request, {key:{} for key in users}, starts, package, {}, archive)


def attach_movies(request, users, starts, package, result, archive=None):
    jobs, partial, since = package
    candidates = {}
    for at, item, tier, audio_only in jobs:
        who = {key for t, key in starts.get(item, ()) if abs(t-at) <= 90000}
        if len(who) != 1:
            partial = True
            continue
        key = next(iter(who))
        previous = candidates.get((key,item))
        if not previous or previous["at"] < at:
            candidates[key,item] = {"at": at, "tier": tier, "audioOnly": audio_only}
    ids = list({item for _,item in candidates})
    movies = {}
    try:
        for i in range(0,len(ids),80):
            batch = ids[i:i+80]
            data = request("Items", {"Ids": ",".join(batch), "EnableImages":"false",
                           "EnableUserData":"false","Limit":len(batch)})
            for media in data["Items"]:
                if media.get("Type") == "Movie":
                    movies[uid(media.get("Id"))] = title(media)
    except Exception:
        partial = True
    history = {} if archive is None else archive
    for (key, item), job in candidates.items():
        if key not in users or item not in movies:
            continue
        films = history.setdefault(key, {})
        if item not in films or films[item]["at"] <= job["at"]:
            films[item] = {**movies[item], **job}
    for key, profile in users.items():
        profile["transcoded"] = sorted(history.get(key, {}).values(),
                                       key=lambda x:x["at"], reverse=True)
    result["encodingSaved"] = archive is not None
    result["encodingPartial"] = partial
    result["encodingSince"] = since


def live_rows(sessions, package, now):
    jobs = package[0] if package else []
    rows = []
    active = [s for s in sessions if s.get("NowPlayingItem") and s.get("UserId")]
    for session in active:
        media = session["NowPlayingItem"]
        play = session.get("PlayState") or {}
        info = session.get("TranscodingInfo") or {}
        method = play.get("PlayMethod")
        mode = {"DirectPlay":"Lecture directe","DirectStream":"Remux","Transcode":"Transcodage"}.get(method,"Lecture")
        tier = ""
        if method=="Transcode" and info.get("IsVideoDirect") is True:
            mode = "Transcodage audio" if info.get("IsAudioDirect") is False else "Remux"
        elif method=="Transcode" and info.get("IsVideoDirect") is False:
            mode = "Transcodage vidéo"
            item = uid(play.get("MediaSourceId")) or uid(media.get("Id"))
            start = session.get("_start")
            hits = [(t,p) for t,k,p,_ in jobs if item and item==k and start
                    and start-15000 <= t <= now+5000 and now-t <= 43200000]
            if hits and sum(uid(s["NowPlayingItem"].get("Id"))==uid(media.get("Id")) for s in active)==1:
                tier = max(hits)[1]
        rows.append({**title(media),"name":clean(session.get("UserName")) or "Profil",
                     "mode":mode,"tier":tier,"paused":bool(play.get("IsPaused"))})
    return rows
