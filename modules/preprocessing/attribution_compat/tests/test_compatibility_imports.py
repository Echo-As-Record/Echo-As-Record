from ear_attribution import MatchConfig, Reference, ScoreDiagnostic, scoring
from ear_attribution.create_place import MAX_GPS_IDS, plan_create_place
from ear_attribution.matching import MatchConfig as MatchingConfig
from ear_attribution.matching import distance_m
from ear_location_attribution import gps_input, selected_place
from ear_recording_attribution import voice_scoring


def test_existing_attribution_import_paths():
    assert MatchingConfig is MatchConfig
    assert Reference is scoring.Reference is voice_scoring.Reference
    assert ScoreDiagnostic is scoring.ScoreDiagnostic is voice_scoring.ScoreDiagnostic
    assert scoring.cosine is voice_scoring.cosine
    assert scoring.rank_identity_matches is voice_scoring.rank_identity_matches
    assert distance_m is gps_input.distance_m
    assert MAX_GPS_IDS == selected_place.MAX_GPS_IDS
    assert callable(plan_create_place)
