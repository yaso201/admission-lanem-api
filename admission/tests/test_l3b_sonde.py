"""L3-b (MANDAT-19, lot sonde) — les ajouts du mandat à `recette_check.py`.

C20 : la valeur des adresses n'est jamais affichée (la sortie de la sonde doit
pouvoir se coller sans fuite). Q1 : la sonde du chemin de l'identité (INT-identity),
cas par cas, sans réseau. V4/Q6 : l'état du pont en comptes (INT-pont-etat).

Les tests de `test_recette_check.py` (hors write-set de MANDAT-19) restent la garde
de structure ; ceux-ci ne couvrent que ce que le mandat ajoute. Style unitaire mocké.
"""

from unittest import TestCase
from unittest.mock import patch

import frappe as _real_frappe


def setUpModule():
    try:
        _real_frappe.local.flags
    except Exception:
        _real_frappe.local.flags = _real_frappe._dict(in_test=True)


RC = "admission.api.recette_check"


class TestC20AdresseJamaisAffichee(TestCase):
    @patch(f"{RC}.frappe")
    def test_adresse_jamais_affichee(self, mf):
        from admission.api.recette_check import _check_url
        mf.conf.get.return_value = "https://adresse-secrete.example.bj"
        status, detail = _check_url("campus_base_url", "x")()
        self.assertEqual(status, "PASS")
        self.assertNotIn("adresse-secrete", detail)
        mf.conf.get.return_value = "http://adresse-secrete.example.bj"
        status, detail = _check_url("campus_base_url", "x")()
        self.assertEqual(status, "FAIL")
        self.assertNotIn("adresse-secrete", detail)


class _ReponseHTTP:
    def __init__(self, status_code, message=None, non_json=False):
        self.status_code = status_code
        self._message = message
        self._non_json = non_json

    def json(self):
        if self._non_json:
            raise ValueError("pas du JSON")
        return {"message": self._message}


class TestSondeIdentite(TestCase):
    """Q1 : 401 = jeton ; 403 « scope » = scope absent ; 403 « Source » = authentifié."""

    CONFIG = {"url": "https://campus-rec.test.invalid", "token": "T" * 40}

    def _sonde(self, reponse=None, exc=None, config="defaut"):
        from admission.api.recette_check import _check_identity_reachable
        config = self.CONFIG if config == "defaut" else config
        with patch("admission.api._config._get_campus_config", return_value=config):
            post = patch("requests.post", side_effect=exc) if exc \
                else patch("requests.post", return_value=reponse)
            with post:
                return _check_identity_reachable()

    def test_refus_d_autorite_apres_la_cle_et_le_scope_rend_pass(self):
        status, detail = self._sonde(_ReponseHTTP(403, {
            "error": "Source « None » non autorisée pour ce client "
                     "(source unique attendue : « admission »)."}))
        self.assertEqual(status, "PASS")
        self.assertIn("authentifié", detail)
        self.assertNotIn(self.CONFIG["token"], detail)

    def test_jeton_refuse(self):
        status, detail = self._sonde(_ReponseHTTP(401, {"error": "Jeton API invalide."}))
        self.assertEqual(status, "FAIL")
        self.assertIn("jeton", detail.lower())

    def test_scope_absent(self):
        status, detail = self._sonde(_ReponseHTTP(403, {
            "error": "Le client n'est pas autorisé pour le scope « identity_inbound »."}))
        self.assertEqual(status, "FAIL")
        self.assertIn("identity_inbound", detail)

    def test_page_interposee_non_json(self):
        status, detail = self._sonde(_ReponseHTTP(200, non_json=True))
        self.assertEqual(status, "FAIL")
        self.assertIn("non-JSON", detail)

    def test_campus_injoignable(self):
        import requests
        status, detail = self._sonde(exc=requests.ConnectionError("boom"))
        self.assertEqual(status, "FAIL")
        self.assertIn("injoignable", detail)

    def test_campus_injoignable_ne_fuit_pas_l_adresse(self):
        # Revue du 15/12 (C20) : le texte réel d'une exception requests porte l'hôte et
        # l'URL — seul le TYPE doit sortir, la sortie de la sonde se colle sans fuite.
        import requests
        exc = requests.ConnectionError(
            "HTTPSConnectionPool(host='campus-rec.test.invalid', port=443): "
            "Max retries exceeded with url: /api/method/x")
        status, detail = self._sonde(exc=exc)
        self.assertEqual(status, "FAIL")
        self.assertNotIn("campus-rec", detail)
        self.assertNotIn("HTTPSConnectionPool", detail)
        self.assertIn("ConnectionError", detail)

    def test_adresse_en_clair_refusee_avant_l_envoi(self):
        # Revue du 15/12 : hors developer_mode, la sonde n'envoie JAMAIS le jeton vers
        # une adresse http — refus avant requests.post.
        from admission.api.recette_check import _check_identity_reachable
        config = {"url": "http://campus-rec.test.invalid", "token": "T" * 40}
        with patch(f"{RC}.frappe") as mf, \
                patch("admission.api._config._get_campus_config", return_value=config), \
                patch("requests.post") as post:
            mf.conf.get.return_value = None  # developer_mode éteint
            status, detail = _check_identity_reachable()
        self.assertEqual(status, "FAIL")
        self.assertIn("https", detail)
        self.assertNotIn("campus-rec", detail)
        post.assert_not_called()

    def test_config_absente(self):
        self.assertEqual(self._sonde(config=None)[0], "FAIL")


class TestPontEtat(TestCase):
    """V4/Q6 : des comptes seuls — PASS calme, WARN sur revue/erreur (signe 5)."""

    @patch(f"{RC}.frappe")
    def test_comptes_seuls_et_pass(self, mf):
        from admission.api.recette_check import _check_pont_etat
        mf.db.count.side_effect = [69, 138, 0, 0, 0]
        status, detail = _check_pont_etat()
        self.assertEqual(status, "PASS")
        self.assertIn("69 dossier(s) + 138 ligne(s) de frais", detail)
        self.assertIn("INS sans accusé : 0", detail)

    @patch(f"{RC}.frappe")
    def test_revue_ou_erreur_rend_warn(self, mf):
        from admission.api.recette_check import _check_pont_etat
        mf.db.count.side_effect = [0, 0, 1, 2, 3]
        status, detail = _check_pont_etat()
        self.assertEqual(status, "WARN")
        self.assertIn("Q6", detail)

    def test_les_deux_sondes_sont_au_gate(self):
        from admission.api.recette_check import CHECKS
        ids = [c[0] for c in CHECKS]
        self.assertIn("INT-identity", ids)
        self.assertIn("INT-pont-etat", ids)
        self.assertEqual(len(ids), len(set(ids)))
