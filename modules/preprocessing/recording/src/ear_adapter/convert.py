"""Recording result types for native recognition providers."""

from ear_recording_interface.audio_models import FileRef

from ear_adapter._audio import AmbientEvent, SpeakerResult

__all__ = ["AmbientEvent", "FileRef", "SpeakerResult"]
