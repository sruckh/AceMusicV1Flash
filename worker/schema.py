from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .engine import Json

Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")]
Operation = Literal[
    "generate",
    "cover",
    "variations",
    "score/generate",
    "score/render",
    "score/transcribe",
    "score/validate",
    "retake",
    "resume",
]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class Sampling(Input):
    temperature: float | None = Field(None, ge=0.05, le=2)
    top_k: int | None = Field(None, ge=1, le=1000)
    top_p: float | None = Field(None, ge=0.01, le=1)
    penalty: float | None = Field(None, ge=1, le=2)
    window: int | None = Field(None, ge=0, le=100)


class Song(Input):
    request_id: Id
    caption: str = Field("", max_length=4096)
    lyrics: str = Field("", max_length=4096)
    instrumental: bool = False
    duration: float | None = Field(None, ge=0.08, le=600)
    max_duration: float | None = Field(None, ge=0.08, le=600)
    seed: int | None = Field(None, ge=0, le=4294967295)
    bpm: float | None = Field(None, ge=0.08, le=300)
    keyscale: str | None = Field(None, max_length=40)
    timesignature: int | None = Field(None, ge=1, le=32)
    streaming: bool = True
    abc: str = Field("", max_length=65536)
    source_audio: str = Field("", max_length=8192)
    preserve: Literal["melody_only", "melody_and_chords"] = "melody_and_chords"
    source_id: Id | None = None
    seconds: float | None = Field(None, ge=0, le=600)
    abc_prefix: str | None = Field(None, min_length=1, max_length=65536)
    count: int = Field(1, ge=1, le=8)
    sampler: Literal["euler", "euler50", "euler16", "ab3", "midpoint"] | None = None
    steps: int | None = Field(None, ge=1, le=100)
    cfg_scale: float | None = Field(None, ge=1, le=20)
    redo: Literal[12, 16, 32] | None = None
    score_batch: Literal[4, 8] | None = None
    sampling: dict[Literal["plan", "abc", "music"], Sampling] | None = None

    def validate_mode(self, mode: str) -> None:
        if self.instrumental and self.lyrics.strip():
            raise HTTPException(422, "Instrumentals cannot have lyrics")
        if mode in ("resume", "finish_paused"):
            if self.model_fields_set - {"request_id"}:
                raise HTTPException(422, "Resume takes only request_id")
            return
        if mode == "retake":
            if (
                not self.source_id
                or self.source_id == self.request_id
                or (self.seconds is None) == (self.abc_prefix is None)
            ):
                raise HTTPException(
                    422, "Retake needs a different source_id and either seconds or abc_prefix"
                )
            if self.model_fields_set - {"request_id", "source_id", "seconds", "abc_prefix", "seed"}:
                raise HTTPException(422, "Retakes inherit their source settings")
            return
        if self.source_id or self.seconds is not None or self.abc_prefix:
            raise HTTPException(422, "Use retake for source_id and cut points")
        if (mode in ("cover", "score/transcribe")) != bool(self.source_audio):
            raise HTTPException(422, "source_audio is required only for cover and score/transcribe")
        if self.abc and (self.source_audio or mode == "score/generate"):
            raise HTTPException(422, "Use score/render to supply ABC")
        if mode in ("score/render", "score/validate") and not self.abc.strip():
            raise HTTPException(422, "ABC is required")
        if mode not in ("score/transcribe", "score/validate") and not self.caption.strip():
            raise HTTPException(422, "Caption is required")
        if len(self.caption) + len(self.lyrics) > 4096:
            raise HTTPException(422, "Combined caption and lyrics cannot exceed 4096 characters")
        if mode == "variations":
            if self.count < 2 or len(self.request_id) > 76:
                raise HTTPException(422, "Use 2..8 variations and ID up to 76 characters")
        elif self.count != 1:
            raise HTTPException(422, "Use variations to request multiple songs")

    def options(self, mode: str) -> Json:
        out = self.model_dump(
            exclude_none=True,
            exclude={
                "request_id",
                "instrumental",
                "source_id",
                "source_audio",
                "preserve",
                "count",
                "abc",
                "seconds",
                "abc_prefix",
            },
        )
        out.update(
            abc=True,
            music=mode != "score/generate",
            concurrency=1,
            score=self.abc,
            lyrics="" if self.instrumental else self.lyrics,
            caption=self.caption or "Validate score",
        )
        return out
