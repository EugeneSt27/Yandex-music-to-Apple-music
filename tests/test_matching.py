import unittest

from music_transfer.models import Artist, ResourceRef, Track
from music_transfer.pipeline.apply_recovery import _safe_match
from music_transfer.pipeline.matching import MatchPreferences, decide, decide_alternative


def source(title: str, artist: str, album: str, duration_ms: int, version: str | None = None):
    return Track(
        ref=ResourceRef(provider="yandex", kind="track", id="1"),
        title=title,
        artists=[Artist(name=artist)],
        album_title=album,
        duration_ms=duration_ms,
        version=version,
    )


def candidate(
    song_id: str,
    title: str,
    artist: str,
    album: str,
    duration_ms: int,
    isrc: str | None = None,
    content_rating: str | None = None,
):
    return {
        "id": song_id,
        "title": title,
        "artist": artist,
        "album": album,
        "duration_ms": duration_ms,
        "isrc": isrc,
        "content_rating": content_rating,
    }


class MatchingTests(unittest.TestCase):
    def test_album_disambiguates_same_recording_on_two_releases(self):
        track = source("Happy New Year", "ABBA", "The Essential Collection", 263_690)
        result = decide(
            track,
            [
                candidate("1", "Happy New Year", "ABBA", "Super Trouper", 263_817),
                candidate("2", "Happy New Year", "ABBA", "The Essential Collection", 264_067),
            ],
        )
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "2")

    def test_exact_artist_and_title_do_not_require_same_album(self):
        track = source("Song", "Artist", "Original Album", 200_000)
        result = decide(track, [
            candidate("1", "Song", "Artist", "Greatest Hits", 200_000)
        ])
        self.assertEqual(result.status, "found")

    def test_transliterated_artist_and_album_choose_right_release(self):
        track = source("Снег кружится", "ВИА Пламя", "Зимняя мелодия", 252_300)
        result = decide(
            track,
            [
                candidate("1", "Снег кружится", "VIA Plamya", "Время Пик", 252_300),
                candidate("2", "Снег кружится", "VIA Plamya", "Зимняя мелодия", 252_309),
            ],
        )
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "2")

    def test_established_english_stage_name_matches_cyrillic_credit(self):
        track = source("Душа", "Хаски", "Новый альбом", 275_170)
        result = decide(track, [
            candidate("1856227388", "Душа", "Husky", "Other release", 275_171),
        ])
        self.assertEqual(result.status, "found")
        self.assertTrue(_safe_match(track, result.selected))

    def test_stage_name_alias_does_not_admit_wrong_song(self):
        track = source("Душа", "Хаски", "Новый альбом", 275_170)
        result = decide(track, [
            candidate("other", "Танцы на снегу", "Husky", "Other release", 275_171),
        ])
        self.assertEqual(result.status, "unresolved")

    def test_near_duration_outweighs_album_on_same_title_and_artist(self):
        track = source("In My Life", "The Rasmus", "Dead Letters", 242_040)
        result = decide(track, [
            candidate("wrong", "In My Life", "The Rasmus", "Dead Letters", 221_333),
            candidate("right", "In My Life", "The Rasmus", "Other release", 242_040),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "right")
        self.assertTrue(_safe_match(track, result.selected))

    def test_unlisted_feature_in_apple_title_matches_primary_artist_and_duration(self):
        track = source("Виски", "Би-2", "Горизонт событий", 197_870)
        result = decide(track, [
            candidate("1", "Виски (feat. John Grant)", "Bi-2", "Different album", 197_880),
        ])
        self.assertEqual(result.status, "found")
        self.assertTrue(_safe_match(track, result.selected))

    def test_different_song_with_same_duration_cannot_outrank_title_match(self):
        track = source("Pressure", "Billy Joel", "Album", 364_670)
        result = decide(track, [
            candidate("wrong", "New York State of Mind", "Billy Joel", "Other", 364_670),
            candidate("title", "Pressure", "Billy Joel", "Other", 277_267),
        ])
        self.assertEqual(result.candidates[0].id, "title")
        self.assertNotEqual(result.status, "found")

    def test_series_note_uses_song_title_and_duration(self):
        track = source("Бабочка моя (OST Бабочка)", "Смешарики", "Бабочка", 120_210)
        result = decide(track, [
            candidate("1", 'Бабочка моя (Из серии "Бабочка")', "Смешарики", "Бабочка",
                      120_215),
        ])
        self.assertEqual(result.status, "found")
        self.assertTrue(_safe_match(track, result.selected))

    def test_russian_yo_spelling_is_same_title(self):
        track = source("Это пройдет", "Порнофильмы", "Album", 236_080)
        result = decide(track, [
            candidate("1", "Это пройдёт", "Pornofilmy", "Other", 236_027),
        ])
        self.assertEqual(result.status, "found")
        self.assertTrue(_safe_match(track, result.selected))

    def test_duration_mismatch_keeps_match_for_review(self):
        track = source("Последний час декабря", "Секрет", "Секрет", 241_680)
        result = decide(
            track,
            [candidate("1", "Последний час декабря", "Gruppa Sekret", "Секрет", 264_560)],
        )
        self.assertEqual(result.status, "ambiguous")
        self.assertIn("Duration", result.reason)

    def test_unconfirmed_feature_version_is_not_auto_selected(self):
        track = source("Падает снег", "Би-2", "Саундтрек", 243_640, "feat. Чичерина")
        result = decide(
            track,
            [candidate("1", "Падает снег", "Bi-2", "Саундтрек", 243_640)],
        )
        self.assertEqual(result.status, "ambiguous")
        self.assertIn("version", result.reason)

    def test_unrelated_candidate_is_unresolved(self):
        track = source("Падает снег", "Би-2", "Саундтрек", 243_640)
        result = decide(
            track,
            [candidate("1", "Небо без края", "Bi-2", "Нечётный воин", 319_067)],
        )
        self.assertEqual(result.status, "unresolved")
        self.assertIsNone(result.selected)

    def test_same_isrc_on_two_releases_is_one_recording(self):
        track = source("Phasing Out", "House of Protection", "", 226_420)
        result = decide(
            track,
            [
                candidate("1", "Phasing Out", "House of Protection", "EP", 226_400, "ABC"),
                candidate("2", "Phasing Out", "House of Protection", "Single", 226_400, "ABC"),
            ],
        )
        self.assertEqual(result.status, "found")

    def test_same_artist_title_and_duration_with_different_isrc_is_one_choice(self):
        track = source("Ты знаешь, кто он", "Anacondaz", "Я тебя никогда", 225_320)
        result = decide(track, [
            candidate("1438577443", "Ты знаешь, кто он", "Anacondaz", "Я тебя никогда",
                      225_320, "RUB861800138"),
            candidate("1453537297", "Ты знаешь, кто он", "Anacondaz", "Я тебя никогда",
                      225_320, "RUB861800149"),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "1438577443")

    def test_dzh_artist_transliteration_finds_matching_remaster(self):
        track = source("Дыши", "Animal ДжаZ", "AZXV", 290_500, "Remastered")
        result = decide(track, [
            candidate("818390893", "Дыши", "Animal Jazz", "Дыши - Single", 288_889),
            candidate("1065445915", "Дыши (Remastered)", "Animal Jazz",
                      "AZXV (Remastered)", 290_500),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "1065445915")

    def test_same_song_editions_with_small_duration_difference_are_one_choice(self):
        track = source("Намасте", "Drummatix", "Намасте", 210_000)
        result = decide(track, [
            candidate("1696657432", "Намасте", "DRUMMATIX", "Намасте - Single", 210_000),
            candidate("1690253101", "Намасте", "DRUMMATIX", "Тайлаган - EP", 206_518),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "1696657432")
        self.assertTrue(_safe_match(track, result.selected))

    def test_feature_in_artist_credit_confirms_source_version(self):
        track = source(
            "VAMPIR", "IC3PEAK", "KISS OF DEATH", 142_250,
            "feat. Oli Sykes of Bring Me The Horizon",
        )
        result = decide(track, [
            candidate("1637162940", "VAMPIR", "IC3PEAK, Oli Sykes & Bring Me The Horizon",
                      "KISS OF DEATH", 142_250),
            candidate("1596964707", "VAMPIR", "IC3PEAK, Oli Sykes & Bring Me The Horizon",
                      "VAMPIR - Single", 143_551),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "1637162940")
        self.assertTrue(_safe_match(track, result.selected))

    def test_remaster_label_does_not_block_exact_recording(self):
        track = source("Maniac", "Michael Sembello", "Flashdance", 244_700, "Remastered")
        result = decide(track, [
            candidate("1", "Maniac", "Michael Sembello", "Soundtrack", 244_707)
        ])
        self.assertEqual(result.status, "found")
        self.assertTrue(_safe_match(track, result.selected))

    def test_live_version_still_requires_confirmation(self):
        track = source("Song", "Artist", "Album", 200_000, "Live")
        result = decide(track, [candidate("1", "Song", "Artist", "Album", 200_000)])
        self.assertEqual(result.status, "ambiguous")

    def test_featured_title_beats_cover_without_album_match(self):
        track = Track(
            ref=ResourceRef(provider="yandex", kind="track", id="1"),
            title="God Is A Weapon",
            artists=[Artist(name="Falling In Reverse"), Artist(name="Marilyn Manson")],
            album_title="God Is A Weapon",
            duration_ms=215_460,
        )
        result = decide(track, [
            candidate("cover", "God Is a Weapon", "Halocene", "God Is a Weapon - Single",
                      214_778),
            candidate("1812675240", "God Is a Weapon (feat. Marilyn Manson)",
                      "Falling In Reverse", "God Is a Weapon (feat. Marilyn Manson) - Single",
                      215_444),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "1812675240")
        self.assertTrue(_safe_match(track, result.selected))

    def test_film_credit_does_not_change_recording_version(self):
        track = source(
            "Dirty Paws",
            "Of Monsters and Men",
            "My Head Is An Animal",
            278_370,
            "из фильма «Невероятная жизнь Уолтера Митти»",
        )
        result = decide(
            track,
            [candidate("1", "Dirty Paws", "Of Monsters and Men", "My Head Is An Animal", 278_293)],
        )
        self.assertEqual(result.status, "found")

    def test_version_in_candidate_title_matches(self):
        track = source("Манекен", "Грязь", "Борис Рыжий", 150_460, "Bonus Track")
        result = decide(
            track,
            [candidate("1", "Манекен (Bonus Track)", "Грязь", "Deluxe", 150_462)],
        )
        self.assertEqual(result.status, "found")

    def test_featured_artist_in_title_matches_source_credits(self):
        track = Track(
            ref=ResourceRef(provider="yandex", kind="track", id="1"),
            title="Чёрный кот",
            artists=[Artist(name="Браво"), Artist(name="Жанна Агузарова")],
            album_title="Песни разных лет",
            duration_ms=173_660,
        )
        result = decide(
            track,
            [
                candidate(
                    "1", "Чёрный кот (feat. Жанна Агузарова)", "Bravo", "Песни разных лет", 173_667
                )
            ],
        )
        self.assertEqual(result.status, "found")

    def test_accent_and_truncated_title_match_on_same_album(self):
        track = source("Despiertame Antes De Que Te Va", "Los Joao", "Conga", 191_140)
        result = decide(
            track,
            [candidate("1", "Despiértame Antes De Que Te Vayas", "Los Joáo", "Conga", 191_147)],
        )
        self.assertEqual(result.status, "found")

    def test_same_title_and_duration_with_wrong_artist_is_unresolved(self):
        track = source("Love Is a Bitch", "Two Feet", "Momentum", 181_460)
        result = decide(
            track,
            [candidate("1", "Love Is a Bitch", "Tiffany Milkey", "Single", 182_625)],
        )
        self.assertEqual(result.status, "unresolved")

    def test_featured_credit_breaks_tie_with_uncredited_version(self):
        track = Track(
            ref=ResourceRef(provider="yandex", kind="track", id="1"),
            title="Creatures of Chaos",
            artists=[Artist(name="The Rasmus"), Artist(name="Theory Of A Deadman")],
            album_title="Creatures of Chaos",
            duration_ms=200_000,
        )
        result = decide(track, [
            candidate("plain", "Creatures of Chaos", "The Rasmus", "Single", 200_000),
            candidate("featured", "Creatures of Chaos (feat. Theory of a Deadman)",
                      "The Rasmus", "Single", 200_000),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "featured")
        self.assertTrue(_safe_match(track, result.selected))

    def test_source_featured_credit_outweighs_plain_album_edition(self):
        track = source("Самый счастливый человек на Земле", "Тараканы!", "Лучшие из лучших",
                       200_000, "feat. Anacondaz")
        result = decide(track, [
            candidate("plain", track.title, "Tarakany!", "Лучшие из лучших", 200_000),
            candidate("featured", f"{track.title} (feat. Anacondaz)", "Tarakany!",
                      "MaximumHappy II", 200_000),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "featured")
        self.assertTrue(_safe_match(track, result.selected))

    def test_unconfirmed_live_version_stays_ambiguous_with_guest_scoring(self):
        track = source("The Lost Song", "The Cat Empire", "The Cat Empire", 200_000,
                       "Live")
        result = decide(track, [
            candidate("studio", "The Lost Song", "The Cat Empire", "The Cat Empire", 200_000)
        ])
        self.assertEqual(result.status, "ambiguous")

    def test_original_artist_ranks_above_duration_matched_cover(self):
        track = source("Drown", "Bring Me The Horizon", "Hellfest", 253_000)
        result = decide(track, [
            candidate("cover", "Drown", "Twinkle Twinkle Little Rock Star",
                      "Lullaby Covers", 252_636),
            candidate("original", "Drown", "Bring Me The Horizon",
                      "Drown - Single", 221_907),
        ])
        self.assertEqual(result.candidates[0].id, "original")
        self.assertNotEqual(result.status, "found")

    def test_alternative_mode_accepts_studio_recording_for_live_source(self):
        track = source("The Lost Song", "The Cat Empire", "The Cat Empire",
                       195_840, "Live")
        result = decide_alternative(track, [
            candidate("studio", "The Lost Song", "The Cat Empire",
                      "The Cat Empire", 195_800),
            candidate("live", "The Lost Song (Live)", "The Cat Empire",
                      "Live Album", 377_000),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "studio")

    def test_alternative_mode_prefers_original_artist_over_duration_matched_cover(self):
        track = source("Drown", "Bring Me The Horizon", "Hellfest", 253_000)
        result = decide_alternative(track, [
            candidate("cover", "Drown", "Twinkle Twinkle Little Rock Star",
                      "Lullaby Covers", 252_636),
            candidate("original", "Drown", "Bring Me The Horizon",
                      "Drown - Single", 221_907),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "original")

    def test_alternative_mode_requires_choice_between_distinct_guests(self):
        track = source("Rabiosa", "Shakira", "", 170_660)
        songs = [
            candidate("cata", "Rabiosa (feat. El Cata)", "Shakira",
                      "Sale el Sol", 170_387),
            candidate("pitbull", "Rabiosa (feat. Pitbull)", "Shakira",
                      "Sale el Sol", 170_600),
        ]
        self.assertEqual(decide_alternative(track, songs).status, "ambiguous")
        chosen = decide_alternative(track, songs, "pitbull")
        self.assertEqual(chosen.status, "found")
        self.assertEqual(chosen.selected.id, "pitbull")

    def test_alternative_mode_does_not_replace_remix_with_plain_version(self):
        track = source("The Way I Am", "Eminem", "Album", 250_000,
                       "Danny Lohner Remix Version")
        result = decide_alternative(track, [
            candidate("plain", "The Way I Am", "Eminem", "Album", 250_000)
        ])
        self.assertEqual(result.status, "ambiguous")

    def test_explicit_beats_clean_with_same_album_and_score(self):
        track = source("HUMBLE.", "Kendrick Lamar", "DAMN.", 177_000)
        result = decide(track, [
            candidate("clean", "HUMBLE.", "Kendrick Lamar", "DAMN.", 177_000,
                      content_rating="clean"),
            candidate("explicit", "HUMBLE.", "Kendrick Lamar", "DAMN.", 177_000,
                      content_rating="explicit"),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "explicit")

    def test_explicit_beats_clean_even_when_clean_has_exact_album_match(self):
        track = source("HUMBLE.", "Kendrick Lamar", "DAMN.", 177_000)
        result = decide(track, [
            candidate("clean", "HUMBLE.", "Kendrick Lamar", "DAMN.", 177_000,
                      content_rating="clean"),
            candidate("explicit_deluxe", "HUMBLE.", "Kendrick Lamar", "DAMN. (Deluxe Edition)",
                      177_000, content_rating="explicit"),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "explicit_deluxe")

    def test_deluxe_beats_standard_and_matching_base_deluxe_beats_unrelated(self):
        track = source("Starboy", "The Weeknd", "Starboy", 230_000)
        result = decide(track, [
            candidate("std", "Starboy", "The Weeknd", "Starboy", 230_000,
                      content_rating="explicit"),
            candidate("other_deluxe", "Starboy", "The Weeknd", "Greatest Hits (Deluxe)", 230_000,
                      content_rating="explicit"),
            candidate("matching_deluxe", "Starboy", "The Weeknd", "Starboy (Deluxe Edition)",
                      230_000, content_rating="explicit"),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "matching_deluxe")

    def test_explicit_non_deluxe_beats_clean_deluxe(self):
        track = source("Song", "Artist", "Album", 200_000)
        result = decide(track, [
            candidate("clean_deluxe", "Song", "Artist", "Album (Deluxe)", 200_000,
                      content_rating="clean"),
            candidate("explicit_std", "Song", "Artist", "Album", 200_000,
                      content_rating="explicit"),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "explicit_std")

    def test_title_and_album_markers_fallback_and_literal_clean_title_is_safe(self):
        track = source("Song", "Artist", "Album", 200_000)
        result = decide(track, [
            candidate("clean_title", "Song (Clean)", "Artist", "Album", 200_000),
            candidate("explicit_title", "Song (Explicit)", "Artist", "Album (Deluxe)", 200_000),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "explicit_title")

        literal = source("Clean", "Taylor Swift", "1989", 271_000)
        literal_result = decide(literal, [
            candidate("std", "Clean", "Taylor Swift", "1989", 271_000),
            candidate("deluxe", "Clean", "Taylor Swift", "1989 (Deluxe)", 271_000),
        ])
        self.assertEqual(literal_result.status, "found")
        self.assertEqual(literal_result.selected.id, "deluxe")

    def test_disabling_explicit_and_deluxe_preferences_restores_album_score_priority(self):
        track = source("Song", "Artist", "Album", 200_000)
        prefs = MatchPreferences(prefer_explicit=False, prefer_deluxe=False)
        result = decide(
            track,
            [
                candidate("clean_exact", "Song", "Artist", "Album", 200_000,
                          content_rating="clean"),
                candidate("explicit_deluxe", "Song", "Artist", "Album (Deluxe)", 200_000,
                          content_rating="explicit"),
            ],
            preferences=prefs,
        )
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "clean_exact")

    def test_decide_alternative_prefers_explicit_and_deluxe(self):
        track = source("Song", "Artist", "Album", 200_000, "Live")
        result = decide_alternative(track, [
            candidate("clean_std", "Song", "Artist", "Album", 200_000, content_rating="clean"),
            candidate("explicit_std", "Song", "Artist", "Album", 200_000,
                      content_rating="explicit"),
            candidate("explicit_deluxe", "Song", "Artist", "Album (Deluxe)", 200_000,
                      content_rating="explicit"),
        ])
        self.assertEqual(result.status, "found")
        self.assertEqual(result.selected.id, "explicit_deluxe")


if __name__ == "__main__":
    unittest.main()
