"""Vérification hors ligne de la projection Jellyfin sans importer Home Assistant."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).parent / "custom_components" / "maison_jellyfin" / "rapport.py"
SPEC = importlib.util.spec_from_file_location("rapport_jellyfin", SOURCE)
rapport = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rapport)

ADMIN, AUTRE, ABSENT, FILM, EPISODE = (n * 32 for n in "abcde")
VERSION_UUID = "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"
JOURNAL = "System/ActivityLog/Entries"
DEBUT = "2026-01-01T00:00:00Z"
SUITE = "2026-01-01T03:00:00+01:00"
DEBUT_MS = 1767225600000
SUITE_MS = DEBUT_MS + 7200000
PRIVE = "CHAMP_FICTIF_NE_PAS_AFFICHER"


def evenement(genre, user=ADMIN, item=FILM, date=DEBUT, niveau="Information"):
    return {"Type": genre, "UserId": user, "ItemId": item, "Date": date,
            "Severity": niveau, "Name": PRIVE, "Overview": PRIVE, "ShortOverview": PRIVE}


class RapportTest(unittest.TestCase):
    def setUp(self):
        self.personnes = [
            {"Id": ADMIN, "Name": "  Zéphyr ", "Policy": {"IsAdministrator": True},
             "LastActivityDate": SUITE, "Password": PRIVE},
            {"Id": AUTRE, "Name": "Aube", "Policy": {"IsDisabled": True}},
            {"Id": "0"*32, "Name": PRIVE}, {"Id": "invalide", "Name": PRIVE},
        ]
        self.lignes = []
        self.documents = {
            FILM: {"Id": FILM, "Type": "Movie", "Name": "Un  film", "Path": PRIVE},
            EPISODE: {"Id": EPISODE, "Type": "Episode", "Name": "Le départ",
                      "SeriesName": "La série", "ParentIndexNumber": 1, "IndexNumber": 8},
        }
        self.appels = []
        self.pannes = set()

    def repondre(self, route, params):
        self.appels.append((route, params.copy()))
        utilisateur = params.get("UserId")
        if (route, utilisateur) in self.pannes:
            raise RuntimeError(PRIVE)
        if route == "Users/Me":
            return {"Id": ADMIN}
        if route == "Users":
            return self.personnes
        if route == JOURNAL:
            return {"Items": self.lignes, "TotalRecordCount": len(self.lignes)}
        if route == "Items" and "Ids" in params:
            return {"Items": [self.documents[i] for i in params["Ids"].split(",")
                              if i in self.documents]}
        if route not in ("Items", "UserItems/Resume") or utilisateur not in (ADMIN, AUTRE):
            raise ValueError("Requête inattendue")
        media = self.documents[FILM if utilisateur == ADMIN else EPISODE]
        data = {"LastPlayedDate": DEBUT, "PlayedPercentage": 42.37, "Key": PRIVE}
        return {"Items": [dict(media, UserData=data)], "TotalRecordCount": 92}

    def test_session_authentifiee_distincte_des_preferences(self):
        import ast
        from types import SimpleNamespace
        source = (SOURCE.parent / "__init__.py").read_text(encoding="utf-8")
        mod = ast.parse(source)
        func = next(f for f in mod.body if getattr(f, "name", "") == "_read_session")
        scope = {"collect": rapport.collect, "_jobs": lambda *_:None}
        exec(compile(ast.Module(body=[func], type_ignores=[]), "<session>", "exec"), scope)
        for utilisateur in (ADMIN, AUTRE, None):
            appels = []
            def lire(route, params):
                appels.append(route)
                if route == "Users/Me":
                    return {"Id": utilisateur}
                return self.repondre(route, params)
            api = SimpleNamespace(_get=lire, user_id=ABSENT)
            if utilisateur == ADMIN:
                self.assertEqual(len(scope["_read_session"](api, None, {})["profiles"]), 2)
                self.assertIn(JOURNAL, appels)
            else:
                with self.assertRaises(PermissionError):
                    scope["_read_session"](api, None, {})
                self.assertNotIn(JOURNAL, appels)
            self.assertEqual(appels[0], "Users/Me")

    def test_films_distincts_et_episodes(self):
        self.lignes=[evenement("VideoPlayback"),evenement("VideoPlayback",item=EPISODE)]
        jobs=[(DEBUT_MS,FILM,"P5",False),(DEBUT_MS+1000,FILM,"P4",False),(DEBUT_MS,EPISODE,"P5",False)]
        r=rapport.collect(self.repondre,ADMIN,(jobs,False,"20260101"))
        self.assertEqual(r["profiles"][1]["transcoded"],[{"title":"Un film","tier":"P4","at":DEBUT_MS+1000,"audioOnly":False}])
        self.assertEqual(r["profiles"][0]["transcoded"],[])
        self.lignes.append(evenement("VideoPlayback",user=AUTRE))
        r=rapport.collect(self.repondre,ADMIN,(jobs,False,""))
        self.assertTrue(r["encodingPartial"])
        self.assertFalse(any(p["transcoded"] for p in r["profiles"]))

    def test_archive_rotation_redemarrage_et_profil_renomme(self):
        self.lignes=[evenement("VideoPlayback")]
        history={}
        pack=([(DEBUT_MS,FILM,"P5",False)],False,"20260101")
        rapport.sync_archive(self.repondre,pack,history)
        history=json.loads(json.dumps(history))
        self.lignes=[]
        self.personnes[0]["Name"]="Zorro"
        self.documents.pop(FILM)
        for jobs in [None, ([],False,"20260105")]:
            result=rapport.collect(self.repondre,ADMIN,jobs,history)
            self.assertEqual(result["profiles"][1]["transcoded"][0]["title"],"Un film")
            self.assertEqual(result["profiles"][0]["transcoded"],[])
            self.assertNotIn(FILM,json.dumps(result))
        self.assertNotIn(PRIVE,json.dumps(history))

    def test_archive_dernier_palier_sans_doublon(self):
        self.lignes=[evenement("VideoPlayback")]
        history={}
        for delta,preset in [(0,"P5"),(1000,"P3"),(0,"P5")]:
            rapport.sync_archive(self.repondre,([(DEBUT_MS+delta,FILM,preset,False)],False,""),history)
        self.assertEqual(list(history[ADMIN]),[FILM])
        self.assertEqual(history[ADMIN][FILM]["tier"],"P3")

    def test_archive_refuse_un_compte_sans_droits_avant_le_journal(self):
        historique = {}
        pack = ([(DEBUT_MS, FILM, "P5", False)], False, "20260101")
        for droit in (False, "true", None):
            with self.subTest(droit=droit):
                self.personnes[0]["Policy"]["IsAdministrator"] = droit
                self.appels.clear()
                with self.assertRaises(PermissionError):
                    rapport.sync_archive(self.repondre, pack, historique)
                self.assertEqual(self.appels, [("Users/Me", {}), ("Users", {})])
                self.assertEqual(historique, {})

    def test_archive_preservee_en_panne_puis_actualisee_sans_doublon(self):
        historique = {}
        self.lignes = [evenement("VideoPlayback")]
        ancien = ([(DEBUT_MS, FILM, "P5", False)], False, "20260101")
        recent = ([(DEBUT_MS + 1000, FILM, "P3", False)], False, "20260101")
        rapport.sync_archive(self.repondre, ancien, historique)
        sauvegarde = json.loads(json.dumps(historique))
        self.assertEqual(sauvegarde[ADMIN][FILM]["tier"], "P5")
        self.pannes = {("Items", None)}
        rapport.sync_archive(self.repondre, recent, historique)
        self.assertEqual(historique, sauvegarde)
        self.pannes.clear()
        for _ in range(2):
            rapport.sync_archive(self.repondre, recent, historique)
            self.assertEqual(list(historique[ADMIN]), [FILM])
            self.assertEqual(historique[ADMIN][FILM]["tier"], "P3")
            self.assertNotIn(PRIVE, json.dumps(historique))

    def test_palier(self):
        f={"Name":"FFmpeg.Transcode-2026-01-01_00-00-00_"+FILM+"_12345678.log"}
        pack=rapport.encoding_jobs([f],lambda n:" -codec:v:0 hevc_nvenc -preset p5",rapport.timezone.utc)
        s={"_start":DEBUT_MS,"NowPlayingItem":self.documents[FILM],"PlayState":{"PlayMethod":"Transcode"},
           "UserId":ADMIN,"TranscodingInfo":{"IsVideoDirect":False}}
        self.assertEqual(rapport.live_rows([s],pack,DEBUT_MS)[0]["tier"],"P5")
        self.assertEqual(rapport.live_rows([s,s],pack,DEBUT_MS)[0]["tier"],"")
        s["PlayState"]["PlayMethod"]="DirectPlay"
        self.assertEqual(rapport.live_rows([s],pack,DEBUT_MS)[0]["tier"],"")

    def collecter(self):
        resultat = rapport.collect(self.repondre, VERSION_UUID)
        texte = json.dumps(resultat, ensure_ascii=False, allow_nan=False)
        for interdit in (PRIVE, ADMIN, VERSION_UUID, AUTRE, ABSENT, FILM, EPISODE):
            self.assertNotIn(interdit, texte)
        return resultat

    def test_refus_avant_le_journal_si_compte_non_admin_ou_absent(self):
        for compte in (AUTRE, ABSENT, None, "0"*32, "invalide", ADMIN):
            with self.subTest(compte=compte):
                if compte == ADMIN:
                    self.personnes[0]["Policy"]["IsAdministrator"] = "true"
                self.appels.clear()
                with self.assertRaises(PermissionError):
                    rapport.collect(self.repondre, compte)
                self.assertEqual(self.appels, [("Users", {})])

    def test_profils_lectures_distinctes_tri_et_titres_sans_brut(self):
        self.lignes = [
            evenement("VideoPlayback", VERSION_UUID), evenement("VideoPlaybackStopped"),
            evenement("VideoPlayback", AUTRE, EPISODE),
            evenement("AudioPlayback", ADMIN, FILM, SUITE),
            evenement("VideoPlayback", ABSENT), evenement("VideoPlayback", date="invalide"),
        ]
        r = self.collecter()
        aube, zephyr = r["profiles"]
        self.assertEqual((aube["name"], zephyr["name"]), ("Aube", "Zéphyr"))
        self.assertTrue(aube["disabled"])
        self.assertEqual(zephyr["last"], SUITE_MS)
        self.assertEqual(r["start"], DEBUT_MS)
        self.assertEqual(zephyr["plays"], [
            {"at": SUITE_MS, "audio": True, "title": "Un film"},
            {"at": DEBUT_MS, "audio": False, "title": "Un film"},
        ])
        self.assertEqual(aube["plays"], [{"at": DEBUT_MS, "audio": False,
                         "series": "La série · S01E08", "title": "Le départ"}])
        self.assertFalse(r["partial"] or r["metadataPartial"])
        lots = [p["Ids"] for route, p in self.appels if "Ids" in p]
        self.assertEqual(lots, [FILM + "," + EPISODE])

    def test_incidents_lies_et_non_attribuables(self):
        self.lignes = [
            evenement("PlaybackError", AUTRE, niveau="Error"),
            evenement("AuthenticationFailed", ADMIN),
            evenement("TaskFailed", None, niveau="Critical"),
            evenement(PRIVE, ABSENT, niveau="Warning"),
            evenement("VideoPlayback", "0"*32, niveau="Fatal"),
        ]
        r = self.collecter()
        aube, zephyr = r["profiles"]
        self.assertEqual([x["title"] for x in aube["errors"]], ["Erreur de lecture"])
        self.assertEqual([x["title"] for x in zephyr["errors"]], ["Échec de connexion"])
        self.assertFalse(aube["plays"] or zephyr["plays"])
        self.assertEqual(len(r["server"]), 3)
        self.assertEqual(sum(x["warning"] for x in r["server"]), 1)

    def test_reprises_et_vus_par_profil(self):
        aube, zephyr = self.collecter()["profiles"]
        self.assertEqual(aube["resume"]["rows"][0]["title"], "Le départ")
        self.assertEqual(zephyr["resume"], {"total": 92, "rows": [
            {"title": "Un film", "at": DEBUT_MS, "percent": 42.4}]})
        self.assertEqual(zephyr["watched"]["rows"], [{"title": "Un film", "at": DEBUT_MS}])
        for route, params in self.appels:
            if route == "Items":
                self.assertEqual(params["IsPlayed"], "true")
                self.assertEqual(params["SortBy"], "DatePlayed")
                self.assertEqual(params["SortOrder"], "Descending")
            elif route == "UserItems/Resume":
                self.assertEqual(params["MediaTypes"], "Video")

    def test_progression_bornee_et_valeurs_absentes(self):
        def reponse(route, params):
            return {"Items": [{"UserData": {"PlayedPercentage": p}}
                              for p in (-1, 150, None, float("nan"), float("inf"), "25")]}
        lignes = rapport.selection(reponse, ADMIN, True)["rows"]
        self.assertEqual([r.get("percent") for r in lignes], [0, 100, None, None, None, None])

    def test_pannes_localisees_sans_fuite_du_message_ni_perte_du_journal(self):
        self.lignes = [evenement("VideoPlayback")]
        self.pannes = {("Items", None), ("Items", AUTRE), ("UserItems/Resume", ADMIN)}
        r = self.collecter()
        aube, zephyr = r["profiles"]
        self.assertTrue(r["metadataPartial"])
        self.assertEqual(zephyr["plays"][0]["title"], "Média indisponible")
        self.assertIsNone(zephyr["resume"])
        self.assertIsNone(aube["watched"])
        self.assertTrue(zephyr["watched"] and aube["resume"])

    def test_journal_tronque_et_limite_de_metadonnees(self):
        self.lignes = [evenement("VideoPlayback"), evenement("VideoPlayback", item=EPISODE)]
        def reponse(route, params):
            if route == JOURNAL:
                return {"Items": self.lignes, "TotalRecordCount": 100}
            return self.repondre(route, params)
        with patch.object(rapport, "MAX_TITLES", 1):
            r = rapport.collect(reponse, ADMIN)
        self.assertTrue(r["partial"] and r["metadataPartial"])
        self.assertCountEqual([v["title"] for v in r["profiles"][1]["plays"]],
                              ["Un film", "Média indisponible"])


if __name__ == "__main__":
    unittest.main()
