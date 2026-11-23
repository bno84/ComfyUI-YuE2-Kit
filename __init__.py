"""YuE2-Kit: score continuation, optional audio input, optional model files, and paired song/score export."""

import asyncio
import json
from pathlib import Path

import folder_paths
from comfy.cli_args import args
from aiohttp import web
from comfy_api.latest import ComfyExtension, io, ui
from comfy_extras.nodes_audio import LoadAudio
from comfy_extras.nodes_yue2 import YuE2GenerateABC
from server import PromptServer

from .flac_tags import music_tags, saved_tags, write_tags
from .history import (SongIndex, embedded_prompt, embedded_song, first_seed, flac_within, lyrics_style, parse_score, player_info,
                      resolve_song, score_label, slice_score, song_detail, summary, tempo)
from .model_files import file_choices, missing_message, resolve, workflow_models
from .planning import check_music_context, extend_abc
from .optional_lora import load_optional_lora
from .saved_score import PROPERTY as SAVED_ABC, embed_abc, strip_queued
from .score import preview as score_preview
from .score_nodes import SCORE_NODES

WEB_DIRECTORY = "./web"

# The template's file nodes describe the default model files; nothing else does.
TEMPLATE_MODELS = workflow_models(json.loads(
    (Path(__file__).parent / "example_workflows" / "YuE2 Kit - Song workflow.json").read_text(encoding="utf-8")))
FILE_FOLDERS = {}


def model_file_node(folder, node_id, display_name, loader, required):
    """A file choice for a native loader, found by name in any subfolder.

    Naming ``name`` in validate_inputs replaces ComfyUI's "value in list" check.
    A required file is still checked before queueing. An optional file is only
    checked when a lazy switch actually asks for its loader, so a missing one
    does not block the paths that do not use it.
    """

    class ModelFile(io.ComfyNode):
        @classmethod
        def define_schema(cls):
            when = "before queueing" if required else "only when the workflow uses it"
            return io.Schema(
                node_id=node_id,
                display_name=display_name,
                category="audio/YuE2",
                description=(
                    f"Chooses a file in models/{folder} for {loader}. The same file name in another "
                    f"subfolder is also found. The file is checked {when}."
                ),
                inputs=[
                    io.Combo.Input("name", options=file_choices(
                        node_id, folder_paths.get_filename_list(folder), required, TEMPLATE_MODELS),
                        tooltip="The template's optional files are listed even when not installed; Model files shows which are."),
                ],
                # Native legacy loaders declare their file list as the input type,
                # which only an Any output can connect to.
                outputs=[io.AnyType.Output("file", display_name="file")],
            )

        @classmethod
        def validate_inputs(cls, name):
            if not required or resolve(name, folder_paths.get_filename_list(folder), host_files=True):
                return True
            return missing_message(folder, name, TEMPLATE_MODELS)

        @classmethod
        def fingerprint_inputs(cls, name):
            return resolve(name, folder_paths.get_filename_list(folder), host_files=True)

        @classmethod
        def execute(cls, name):
            found = resolve(name, folder_paths.get_filename_list(folder), host_files=True)
            if found is None:
                raise ValueError(missing_message(folder, name, TEMPLATE_MODELS))
            return io.NodeOutput(found)

    ModelFile.__name__ = ModelFile.__qualname__ = node_id.removeprefix("bno84.")
    FILE_FOLDERS[node_id] = folder
    return ModelFile


CheckpointFile = model_file_node(
    "checkpoints", "bno84.CheckpointFile", "Checkpoint file", "Load Checkpoint", required=True)
OptionalAudioEncoderFile = model_file_node(
    "audio_encoders", "bno84.OptionalAudioEncoderFile", "Audio encoder file (optional)", "Audio Encoder Loader", required=False)
OptionalLoraFile = model_file_node(
    "loras", "bno84.OptionalLoraFile", "LoRA file (optional)", "Load LoRA", required=False)


class OptionalModelLora(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="bno84.OptionalModelLora",
            display_name="Load LoRA (Model Only, Optional)",
            category="audio/YuE2",
            description="Apply a ComfyUI-format LoRA to the acoustic model. (none) or strength zero passes the model through unchanged.",
            inputs=[
                io.Model.Input("model"),
                # The template's NAR LoRA is listed even when absent, so it can be chosen and its link used.
                io.Combo.Input("lora_name", options=["(none)", *file_choices(
                    "bno84.OptionalModelLora", folder_paths.get_filename_list("loras"), False, TEMPLATE_MODELS)]),
                io.Float.Input("strength_model", default=1.0, min=-100.0, max=100.0, step=0.01),
            ],
            outputs=[io.Model.Output()],
        )

    @classmethod
    def validate_inputs(cls, lora_name, strength_model):
        if lora_name == "(none)" or strength_model == 0:
            return True
        if resolve(lora_name, folder_paths.get_filename_list("loras"), host_files=True):
            return True
        return missing_message("loras", lora_name, TEMPLATE_MODELS)

    @classmethod
    def execute(cls, model, lora_name, strength_model):
        return io.NodeOutput(load_optional_lora(model, lora_name, strength_model))


class ModelStatus(io.ComfyNode):
    """Display only: the frontend lists the known model files and whether they are installed."""

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="bno84.ModelStatus",
            display_name="Model files",
            category="audio/YuE2",
            description="Shows the model files the workflow's file nodes select, whether each is installed, and where to get described ones. Not part of the prompt.",
            inputs=[],
            outputs=[],
        )

    @classmethod
    def execute(cls):
        return io.NodeOutput()


if getattr(PromptServer, "instance", None) is not None:
    @PromptServer.instance.routes.post("/yue2-kit/resolve")
    async def resolve_model_files(request):
        """For each {type, name}: its models folder and the installed entry, or null for other node types."""
        found = []
        for item in await request.json():
            folder = FILE_FOLDERS.get(item.get("type"))
            found.append(folder and {
                "folder": folder, "installed": resolve(str(item.get("name", "")), folder_paths.get_filename_list(folder)),
            })
        return web.json_response(found)


class SongHistory(io.ComfyNode):
    """Display only: the frontend lists saved songs and restores their settings into the graph."""

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="bno84.SongHistory",
            display_name="Song history",
            category="audio/YuE2",
            description=(
                "Lists songs saved as FLAC + ABC pairs, newest first. Play them, select bars to reuse as a "
                "reference, and restore the seed, lyrics and style they were made with. Not part of the prompt."
            ),
            inputs=[],
            outputs=[],
        )

    @classmethod
    def execute(cls):
        return io.NodeOutput()


SONGS = SongIndex()


def _bad_request(error):
    return web.json_response({"error": str(error)}, status=400)


if getattr(PromptServer, "instance", None) is not None:
    @PromptServer.instance.routes.post("/yue2-kit/score/preview")
    async def preview_score(request):
        try:
            body = await request.json()
            return web.json_response(score_preview(**body))
        except (ValueError, TypeError, KeyError, ZeroDivisionError) as error:
            return _bad_request(error)

    @PromptServer.instance.routes.post("/yue2-kit/score/label")
    async def label_score(request):
        """Summaries such as "12 bars · 158 BPM · 4/4 · Bm" for {"abc": [...]}; null for a score that cannot be read."""
        try:
            scores = (await request.json())["abc"]
        except (ValueError, TypeError, KeyError) as error:
            return _bad_request(error)
        labels = []
        for abc in scores if isinstance(scores, list) else []:
            try:
                labels.append(score_label(abc))
            except (ValueError, TypeError, KeyError, ZeroDivisionError):
                labels.append(None)
        return web.json_response({"labels": labels})

    @PromptServer.instance.routes.get("/yue2-kit/history")
    async def list_songs(request):
        try:
            offset = max(0, int(request.query.get("offset", 0)))
            limit = min(100, max(1, int(request.query.get("limit", 20))))
        except ValueError as error:
            return _bad_request(error)
        found = await asyncio.to_thread(
            SONGS.list, folder_paths.get_output_directory(), request.query.get("q", ""), offset, limit)
        return web.json_response(found)

    @PromptServer.instance.routes.get("/yue2-kit/history/song")
    async def get_song(request):
        try:
            return web.json_response(await asyncio.to_thread(
                song_detail, folder_paths.get_output_directory(), request.query.get("path", "")))
        except (OSError, ValueError) as error:
            return _bad_request(error)

    @PromptServer.instance.routes.post("/yue2-kit/history/slice")
    async def slice_song(request):
        try:
            body = await request.json()
            _, song = resolve_song(folder_paths.get_output_directory(), str(body.get("path", "")))
            abc, warnings = slice_score(song["abc"], int(body["start"]), int(body["end"]))
        except (OSError, ValueError, KeyError, TypeError) as error:
            return _bad_request(error)
        return web.json_response({"abc": abc, "warnings": warnings})

    @PromptServer.instance.routes.get("/yue2-kit/song-data")
    async def song_data(request):
        """A YuE2-Kit FLAC's embedded prompt, workflow and score, as stored. Named like Load Audio's choice."""
        try:
            # Our own containment check: older ComfyUI's get_annotated_filepath has none.
            name, base = folder_paths.annotated_filepath(request.query.get("audio", ""))
            path = flac_within(base or folder_paths.get_input_directory(), name)
            tags, abc = await asyncio.to_thread(embedded_song, path)
        except (OSError, ValueError) as error:
            return _bad_request(error)
        return web.json_response({"prompt": tags.get("prompt", ""), "workflow": tags.get("workflow", ""), "abc": abc})


# Defaults from the instrumental LoRA's model card: its untimed caption form and example style.
# https://huggingface.co/Mothersuperior/YuE2-instrumental-cot-full-loras#prompting-three-caption-styles
INSTRUMENTAL_LYRICS = "[intro]\n[verse]\n[chorus]\n[bridge]\n[chorus]\n[outro]"
INSTRUMENTAL_STYLE = "dark ambient, water phone, theremin, piano, slow"


class LyricsStyle(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="bno84.LyricsStyle",
            display_name="Lyrics + style",
            category="audio/YuE2",
            description="Base and Instrumental lyrics and style, each kept separately; instrumental picks which pair is output and selects the instrumental LoRA. Instrumental format warnings are advisory; text is passed through unchanged.",
            inputs=[
                io.Boolean.Input("instrumental", default=False),
                io.String.Input("lyrics", multiline=True, default="", dynamic_prompts=False,
                                tooltip="Base lyrics with section tags such as [verse] and [chorus]."),
                io.String.Input("style", multiline=True, default="", dynamic_prompts=False,
                                tooltip="YuE2 style tags: genre, instruments, mood, and BPM."),
                # Appended after the original three, so older saved widget values still line up.
                # Optional: older API prompts lack them and keep their single pair.
                io.String.Input("instrumental_lyrics", multiline=True, default=INSTRUMENTAL_LYRICS, dynamic_prompts=False, optional=True,
                                tooltip="Instrumental: [instrumental], lowercase section tags, or timed tags such as [intro 0:00-0:15]. One tag per line; no sung words or production notes."),
                io.String.Input("instrumental_style", multiline=True, default=INSTRUMENTAL_STYLE, dynamic_prompts=False, optional=True,
                                tooltip="YuE2 style tags for the instrumental: genre, instruments, mood, and BPM."),
            ],
            outputs=[
                io.String.Output("lyrics", display_name="Lyrics"),
                io.String.Output("style", display_name="Style"),
                io.Boolean.Output("instrumental", display_name="Instrumental"),
            ],
        )

    @classmethod
    def execute(cls, instrumental, lyrics, style, instrumental_lyrics=None, instrumental_style=None):
        if instrumental:
            return io.NodeOutput(lyrics if instrumental_lyrics is None else instrumental_lyrics,
                                 style if instrumental_style is None else instrumental_style, True)
        return io.NodeOutput(lyrics, style, False)


class OptionalLoadAudio(LoadAudio):
    @classmethod
    def define_schema(cls):
        source = LoadAudio.define_schema()
        source.inputs[0].options.insert(0, "(none)")
        source.inputs[0].default = "(none)"
        return io.Schema(
            node_id="bno84.OptionalLoadAudio",
            display_name="Load Audio (Optional)",
            category="audio/YuE2",
            description="Deprecated: drop audio on YuE2 Advanced Score to transcribe it. "
                        "Native audio loader with a (none) choice for an inactive transcription branch.",
            is_deprecated=True,
            inputs=source.inputs,
            outputs=[io.Audio.Output()],
        )

    @classmethod
    def validate_inputs(cls, audio):
        return True if audio == "(none)" else LoadAudio.validate_inputs(audio)

    @classmethod
    def fingerprint_inputs(cls, audio):
        return None if audio == "(none)" else LoadAudio.fingerprint_inputs(audio)

    @classmethod
    def execute(cls, audio):
        if audio == "(none)":
            raise ValueError("Choose a source audio file before enabling SheetSage2 transcription.")
        return LoadAudio.execute(audio)


class ReferenceInput(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        files = LoadAudio.define_schema().inputs[0].options
        return io.Schema(
            node_id="bno84.ReferenceInput",
            display_name="Reference input",
            category="audio/YuE2",
            description="Deprecated: YuE2 Advanced Score takes a pasted or dropped ABC, and transcribes dropped audio.",
            is_deprecated=True,
            inputs=[
                io.Combo.Input("source", options=["None", "ABC", "Transcribe"], default="None"),
                io.String.Input("abc", multiline=True, default="", dynamic_prompts=False),
                io.Combo.Input("audio", options=["", *files], default=""),
                io.Boolean.Input("extend", default=False),
                io.Combo.Input("transcription_mode", options=["full", "melody"], default="full",
                               tooltip="Match YuE2 score mode: full includes chords; melody transcribes melody only."),
                io.AnyType.Input("transcription_model", optional=True, lazy=True,
                                 tooltip="Connect Audio encoder file (optional) or a loaded AUDIO_ENCODER. Used only by Transcribe now."),
            ],
            outputs=[
                io.String.Output("abc", display_name="ABC"),
                io.Audio.Output("audio", display_name="Audio"),
                io.Boolean.Output("use_reference", display_name="Use reference"),
                io.Boolean.Output("transcribe", display_name="Transcribe"),
                io.Boolean.Output("extend", display_name="Extend"),
            ],
        )

    @classmethod
    def validate_inputs(cls, source, abc, audio):
        if source not in ("None", "ABC", "Transcribe"):
            return "Choose None, ABC, or Transcribe as the reference source."
        if source == "ABC" and not abc.strip():
            return "Reference ABC is empty. Paste a score or drop an .abc file."
        if source == "Transcribe":
            return LoadAudio.validate_inputs(audio)
        return True

    @classmethod
    def fingerprint_inputs(cls, source, audio, **kwargs):
        return LoadAudio.fingerprint_inputs(audio=audio) if source == "Transcribe" else None

    @classmethod
    def check_lazy_status(cls, **kwargs):
        # The button queues its own job; ordinary execution never needs the model file.
        return []

    @classmethod
    def execute(cls, source, abc, audio, extend, transcription_mode="full", transcription_model=None):
        valid = cls.validate_inputs(source, abc, audio)
        if valid is not True:
            raise ValueError(valid)
        payload = LoadAudio.execute(audio=audio)[0] if source == "Transcribe" else None
        return io.NodeOutput(
            abc if source == "ABC" else "", payload,
            source != "None", source == "Transcribe", source != "None" and extend,
        )


class YuE2ExtendABC(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="bno84.YuE2ExtendABC",
            display_name="YuE2 Extend ABC",
            category="model/conditioning/yue2",
            description="Deprecated: use Generate continuation in YuE2 Advanced Score. "
                        "Continue the supplied score with the native YuE2 planner, preserving it as an unchanged prefix. max_abc_tokens budgets new tokens, not the total score length.",
            is_deprecated=True,
            inputs=[io.String.Input("abc", force_input=True), *YuE2GenerateABC.define_schema().inputs],
            outputs=[io.String.Output(display_name="abc")],
        )

    @classmethod
    def execute(cls, **kwargs):
        abc = extend_abc(**kwargs)
        tokens = kwargs["clip"].tokenize(kwargs["style"], lyrics=kwargs["lyrics"], cot=kwargs["mode"], abc=abc)
        check_music_context(tokens, summary(parse_score(abc))["seconds"])
        return io.NodeOutput(abc)


class SaveYuE2Bundle(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="bno84.SaveYuE2Bundle",
            display_name="Save YuE2 FLAC + ABC",
            category="audio/YuE2",
            inputs=[
                io.Audio.Input("audio"),
                io.String.Input("abc", force_input=True),
                io.String.Input("filename_prefix", default="audio/yue2/song"),
                # Optional: older API prompts lack it. The frontend shows it under filename_prefix.
                io.Boolean.Input("flac_player_info", display_name="FLAC player info", default=False, optional=True,
                                 tooltip="Also write the title, artist, lyrics, style (as the comment), BPM and key into the FLAC, "
                                         "where music players show them. BPM and key come from the ABC. This rewrites "
                                         "the saved FLAC's metadata, not its audio. Skipped with --disable-metadata."),
                io.String.Input("flac_artist", display_name="FLAC artist", default="", optional=True,
                                tooltip="Written to the FLAC with FLAC player info, and passed to the artist output. Empty: none."),
                io.String.Input("flac_title", display_name="FLAC title", default="", optional=True,
                                tooltip="Written to the FLAC with FLAC player info, and passed to the title output. "
                                        "Empty: none, and players show the file name."),
                io.Boolean.Input("flac_instrumental_lyrics", display_name="FLAC lyrics for instrumental", default=True, optional=True,
                                 tooltip="Also write lyrics for instrumental mode, its section tags such as [intro], into FLAC player info."),
                # Link-only, for FLAC player info; unconnected or empty means none.
                io.String.Input("lyrics", force_input=True, optional=True,
                                tooltip="Written to the FLAC's lyrics with FLAC player info. Such as Lyrics + style's Lyrics."),
                io.String.Input("style", force_input=True, optional=True,
                                tooltip="Written as the FLAC's comment with FLAC player info. Such as Lyrics + style's Style."),
                io.Boolean.Input("instrumental", force_input=True, optional=True,
                                 tooltip="Whether the lyrics are for instrumental mode, such as Lyrics + style's Instrumental."),
            ],
            hidden=[io.Hidden.prompt, io.Hidden.extra_pnginfo, io.Hidden.unique_id],
            # Title and artist come after the original three, so saved links keep their slots.
            outputs=[
                io.String.Output("files"),
                io.Audio.Output("audio"),
                io.String.Output("abc"),
                io.String.Output("title", tooltip="FLAC title, trimmed; empty when not set."),
                io.String.Output("artist", tooltip="FLAC artist, trimmed; empty when not set."),
            ],
            is_output_node=True,
        )

    @classmethod
    def fingerprint_inputs(cls, **kwargs):
        # Export again even when a fixed seed lets all generation nodes be cached.
        return float("nan")

    @classmethod
    def execute(cls, audio, abc, filename_prefix, flac_player_info=False, flac_artist="", flac_title="",
                flac_instrumental_lyrics=True, lyrics="", style="", instrumental=False):
        if not abc.strip():
            raise ValueError("An ABC score is required; connect YuE2 Generate ABC.")
        # The embedded workflow is the source of truth for the score; the .abc file is a working copy.
        embed_abc(cls.hidden.extra_pnginfo, cls.hidden.unique_id, abc)
        saved = ui.AudioSaveHelper.save_audio(
            audio, filename_prefix, io.FolderType.output, cls, format="flac"
        )
        info = music_tags(abc, flac_title, flac_artist, style, lyrics, instrumental, flac_instrumental_lyrics)
        player_info = info if flac_player_info and not args.disable_metadata else {}
        # The score is in the workflow and also in its own comment, for hosts that drop the workflow.
        tags = saved_tags(abc, player_info, metadata=not args.disable_metadata)
        files, scores = [], []
        for result in saved:
            path = Path(folder_paths.get_output_directory()) / result.subfolder / result.filename
            if tags:
                write_tags(path, tags)
            score = path.with_suffix(".abc")
            # Never infer the filename by scanning for the newest audio file.
            with score.open("x", encoding="utf-8") as handle:
                handle.write(abc)
            files.extend([str(path), str(score)])
            scores.append(ui.SavedResult(score.name, result.subfolder, io.FolderType.output))
        return io.NodeOutput("\n".join(files), audio, abc,
                             # Title and artist are passed on even when the FLAC is not rewritten.
                             info.get("TITLE", ""), info.get("ARTIST", ""),
                             # "files" declares the .abc like core Save Text does, so hosts that keep
                             # declared outputs, such as Comfy on Civitai, keep it too.
                             ui={**ui.SavedAudios(saved).as_dict(), "files": scores, SAVED_ABC: [abc]})


if getattr(PromptServer, "instance", None) is not None:
    PromptServer.instance.add_on_prompt_handler(strip_queued)


class EmbedYuE2KitSong(io.ComfyNode):
    """A YuE2-Kit FLAC, with the prompt, workflow and score it embeds stored in this node.

    Choosing the FLAC copies them into the node, so a workflow that embeds
    itself, such as a video's, carries the song's settings too. The outputs
    are read from the stored copies; only the audio is read from the file.
    """

    @classmethod
    def define_schema(cls):
        stored = dict(multiline=True, default="", dynamic_prompts=False)
        return io.Schema(
            node_id="bno84.EmbedYuE2KitSong",
            display_name="Embed YuE2 Kit song",
            category="audio/YuE2",
            description="Embeds a YuE2-Kit FLAC's settings in this workflow: choosing the FLAC stores the prompt, "
                        "workflow and score it embeds in this node. Outputs its audio and the settings it was made with.",
            inputs=[
                # Load Audio's own choice and upload: the FLAC can come from anywhere.
                LoadAudio.define_schema().inputs[0],
                io.String.Input("song_prompt", **stored, tooltip="The FLAC's embedded prompt, stored when the FLAC is chosen."),
                io.String.Input("song_workflow", **stored, tooltip="The FLAC's embedded workflow, stored when the FLAC is chosen."),
                io.String.Input("song_abc", **stored, tooltip="The FLAC's embedded score, stored when the FLAC is chosen."),
            ],
            outputs=[
                io.Audio.Output("audio"),
                io.String.Output("abc"),
                io.Float.Output("abc_seconds", tooltip="Nominal score duration from its tempo and meter."),
                io.Int.Output("bars"),
                io.Float.Output("tempo", tooltip="Quarter notes per minute, from the score's Q: field; 0 when absent."),
                io.String.Output("meter"),
                io.String.Output("key"),
                io.String.Output("lyrics", tooltip="The lyrics the song used: the Instrumental pair for an instrumental song."),
                io.String.Output("style"),
                io.Boolean.Output("instrumental"),
                io.Int.Output("seed", tooltip="The seed typed in where the song started, not a derived one; 0 when absent."),
                io.String.Output("title", tooltip="FLAC title typed into the song's save node."),
                io.String.Output("artist", tooltip="FLAC artist typed into the song's save node."),
            ],
        )

    @classmethod
    def validate_inputs(cls, audio, song_prompt, song_abc, **kwargs):
        if not song_prompt.strip() or not song_abc.strip():
            return "No song data stored. Choose a YuE2-Kit FLAC to store its settings and score in this node."
        return LoadAudio.validate_inputs(audio)

    @classmethod
    def fingerprint_inputs(cls, audio, **kwargs):
        return LoadAudio.fingerprint_inputs(audio)

    @classmethod
    def execute(cls, audio, song_prompt, song_workflow, song_abc):
        tags, _ = embedded_song(folder_paths.get_annotated_filepath(audio))
        if tags.get("prompt", "") != song_prompt:
            raise ValueError(f"The stored song data is not from {audio}. Choose the FLAC again to store its data.")
        audio = LoadAudio.execute(audio=audio)[0]
        prompt = embedded_prompt({"prompt": song_prompt}) or {}
        score = summary(parse_score(song_abc))
        fields = score["fields"]
        found = lyrics_style(prompt)
        key = fields.get("K", "").split()
        info = player_info(prompt)
        return io.NodeOutput(
            audio, song_abc, score["seconds"], score["bars"], tempo(fields.get("Q", "")) or 0.0,
            fields.get("M", ""), key[0] if key else "", found["lyrics"], found["style"], bool(found["instrumental"]),
            first_seed(prompt) or 0, info["title"], info["artist"],
        )


class YuE2KitExtension(ComfyExtension):
    async def get_node_list(self):
        return [
            SaveYuE2Bundle, OptionalLoadAudio, ReferenceInput, YuE2ExtendABC, LyricsStyle,
            CheckpointFile, OptionalAudioEncoderFile, OptionalLoraFile, OptionalModelLora, ModelStatus,
            SongHistory, EmbedYuE2KitSong, *SCORE_NODES,
        ]



async def comfy_entrypoint():
    return YuE2KitExtension()
