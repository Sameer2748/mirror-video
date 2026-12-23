"""Whisper's invented subtitle credits must not reach the subtitles (ROTB FR ep1: "Sous 'Amara -titres .org")."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline_tools"))
import mksrt


def words(text, t=0.0, same=False):
    return [(t if same else t + k * .3, (t if same else t + k * .3) + .2, w) for k, w in enumerate(text.split())]


def left(ws):
    return " ".join(w[2] for w in mksrt.drop_hallucinations(ws)[0])


def test_rotb_ep1_as_whisper_gave_it():
    ws = [(647.78, 648.04, "sera"), (648.04, 648.8, "exécutée."), (648.8, 649.0, "Sous")] + \
         words("'Amara -titres .org communauté d la par réalisés", 649.36, same=True)
    assert left(ws) == "sera exécutée."


def test_rotb_ep29_first_word_far_ahead():
    ws = [(621.08, 621.62, "commença."), (621.62, 621.82, "Sous")] + words("'Amara -titres .org communauté d la par réalisés", 623.26, same=True)
    assert left(ws) == "commença."


@pytest.mark.parametrize("credit", [
    "Sous-titres réalisés par la communauté d'Amara.org", "Sous -titres réalisés para la communauté d 'Amara .org",
    "Sous-titrage Société Radio-Canada", "Sous-titrage ST' 501", "❤️ par SousTitreur.com", "Subtítulos realizados por la comunidad de Amara.org",
    "Legendas pela comunidade Amara.org", "Untertitel der Amara.org-Community", "Untertitel im Auftrag des ZDF für funk, 2017",
    "Sottotitoli creati dalla comunità Amara.org", "Sottotitoli e revisione a cura di QTSS", "Subtitles by the Amara.org community"])
def test_the_known_credits_in_every_language(credit):
    assert left(words("Il est parti.") + words(credit, 5)).strip("❤️ ") == "Il est parti."


@pytest.mark.parametrize("credit", [
    "Sous -titrage 501 ST'", "-titrage Sous ST' 501", "QTSS a cura di", "Sottotitoli a cura QTSS di", "2020 Auftrag ZDF, des im", "Sous 'Amara",
    "Subtítulos", "Thank you for watching!"])
def test_credits_seen_jumbled_in_finished_episodes(credit):
    """BTRFRUS 98, TRAFRDECLEANFILE 27, TABPGCIT 100, IMTSITDE 17, IMTSDEUS 285, IMTSFRDE 84, WBTESP 180, WBTDEUS 200."""
    assert left(words("Il est parti.") + words(credit, 5, same=True)) == "Il est parti."


@pytest.mark.parametrize("line", [
    "Sorrise, amara.", "Una risata amara a cura di nessuno.", "ses camarades de promotion étaient là", "Que la llamara por su nombre.",
    "Amara est arrivée par la porte.", "Je suis avec Amara, dit la reine de la communauté.", "Il regarda sous la table et par la fenêtre.",
    "Les titres de la maison sont à lui.", "He said Amara was there by the door."])
def test_real_lines_stay(line):
    assert left(words(line)) == line
