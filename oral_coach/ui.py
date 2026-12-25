"""Gradio + FastRTC unified web UI for Coach and Duplex oral English practice.

Exposes the interface exclusively through Gradio's built-in `share=True` link
(no ngrok, SSH tunnels, or external proxy tunnels).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable

import numpy as np

from oral_coach.coordinator import ModelCoordinator
from oral_coach.duplex import MOSHI_SAMPLE_RATE
from oral_coach.gpu_config import format_config_summary
from oral_coach.prompts import DEFAULT_SCENARIO_KEY, SCENARIOS
from oral_coach.session import list_saved_sessions
from oral_coach.tts import KOKORO_VOICES

DEFAULT_STUN_CONFIG: dict[str, Any] = {
    "iceServers": [
        {"urls": ["stun:stun.l.google.com:19302"]},
        {"urls": ["stun:stun1.l.google.com:19302"]},
    ]
}


def build_rtc_configuration(hf_token: str | None = None) -> Any:
    """Resolve FastRTC WebRTC ICE/TURN configuration safely for Colab share=True."""
    try:
        import fastrtc  # type: ignore[import-not-found]

        # Prefer Cloudflare TURN via Hugging Face when available (essential behind Colab NAT).
        cf_fn = getattr(fastrtc, "get_cloudflare_turn_credentials", None)
        if callable(cf_fn):
            try:
                creds = cf_fn(hf_token=hf_token) if hf_token else cf_fn()
                if creds:
                    return creds
            except TypeError:
                try:
                    creds = cf_fn()
                    if creds:
                        return creds
                except Exception:
                    pass
            except Exception:
                pass

        hf_turn_fn = getattr(fastrtc, "get_hf_turn_credentials", None)
        if callable(hf_turn_fn) and hf_token:
            try:
                creds = hf_turn_fn(token=hf_token)
                if creds:
                    return creds
            except Exception:
                pass
    except Exception:
        pass
    return DEFAULT_STUN_CONFIG


def _format_transcript_markdown(coordinator: ModelCoordinator) -> str:
    turns = coordinator.coach.session.turns
    if not turns:
        return "_点击上方麦克风开始用英语对话，或点击「让 Emma 开场」听第一句提示。_"
    return "\n\n".join(turn.format_line() for turn in turns)


def _format_silent_counter(coordinator: ModelCoordinator) -> str:
    count = len(coordinator.coach.session.silent_notes)
    turns = coordinator.coach.session.user_turn_count()
    return (
        f"🎯 已对话 **{turns}** 轮 ｜ 后台静默记录待复盘表达：**{count}** 条"
        "（对话中不会打断你，点击「结束并复盘」统一查看）"
    )


def _format_duplex_perf(coordinator: ModelCoordinator) -> str:
    timing = getattr(coordinator.duplex, "timing", None)
    if timing is None:
        return ""
    return f"⏱️ {timing.summary_zh()}"


def _session_file_choices(coordinator: ModelCoordinator) -> list[str]:
    return [str(p) for p in list_saved_sessions(coordinator.paths)]


def _read_session_file(path_str: str | None) -> str:
    if not path_str:
        return "_暂无历史复盘记录。完成一次练习并点击「结束并复盘」后，报告会自动保存到这里。_"
    path = Path(path_str)
    if not path.exists():
        return f"_未找到文件：`{path}`_"
    return path.read_text(encoding="utf-8")


def _make_duplex_stream_handler(
    coordinator: ModelCoordinator,
    *,
    on_text: Callable[[str], None] | None = None,
    on_start: Callable[[], None] | None = None,
    on_step: Callable[[], None] | None = None,
    on_input: Callable[[float, float], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> Any:
    """Build a FastRTC AsyncStreamHandler bridged to Moshi / PersonaPlex.

    ``on_text`` receives Moshi's live text pieces (used for avatar subtitles), ``on_start``
    fires once the engine is loaded and ``on_error`` gets a short message if loading or a
    frame fails; all are optional.

    FastRTC runs ``start_up()`` and ``receive()`` concurrently as soon as WebRTC connects.
    So: every engine call goes through the engine's single CUDA thread (moshi's CUDA
    Graphs must be captured and replayed on one thread, and the thread also serialises
    load / step / reset / unload), and ``receive()`` drops frames until ``start_up()`` —
    ``ensure_duplex_ready()`` (unloads the Coach models) + ``load()`` — has finished.
    """
    from fastrtc import AsyncStreamHandler  # type: ignore[import-not-found]

    from oral_coach.duplex import cuda_executor_for

    def _report(message: str) -> None:
        if on_error is not None:
            try:
                on_error(message)
            except Exception:
                pass

    class _DuplexWebRTCHandler(AsyncStreamHandler):
        def __init__(self) -> None:
            super().__init__(
                expected_layout="mono",
                output_sample_rate=MOSHI_SAMPLE_RATE,
                input_sample_rate=MOSHI_SAMPLE_RATE,
            )
            self._out_queue: asyncio.Queue[tuple[int, np.ndarray]] = asyncio.Queue()
            self._ready = False
            self._failed = ""
            self.dropped_frames = 0

        def copy(self) -> "_DuplexWebRTCHandler":
            return _DuplexWebRTCHandler()

        @staticmethod
        def _prepare() -> None:
            # Runs on the CUDA thread: free Coach VRAM, then load Moshi exactly once.
            coordinator.ensure_duplex_ready()
            coordinator.duplex.load()

        async def start_up(self) -> None:
            loop = asyncio.get_running_loop()
            cuda = cuda_executor_for(coordinator.duplex)
            message = ""
            try:
                await loop.run_in_executor(cuda.executor, self._prepare)
            except Exception as exc:  # keep only the text, never the traceback
                message = f"Duplex 启动失败：{exc}"
            if message:
                self._failed = message
                _report(message)
                return
            self._ready = True
            if on_start is not None:
                try:
                    on_start()
                except Exception:
                    pass

        async def receive(self, frame: tuple[int, np.ndarray]) -> None:
            if on_input is not None:
                try:  # input RMS (0..1) for the engine's idle timer
                    pcm = np.asarray(frame[1])
                    scale = 32768.0 if np.issubdtype(pcm.dtype, np.integer) else 1.0
                    sr = float(frame[0]) or 24000.0
                    on_input(float(np.sqrt(np.mean((pcm.astype(np.float32) / scale) ** 2))) if pcm.size else 0.0,
                             float(pcm.shape[-1]) / sr)
                except Exception:
                    pass
            if not self._ready or self._failed:
                self.dropped_frames += 1  # not loaded yet (or failed): drop, never load here
                return
            loop = asyncio.get_running_loop()
            cuda = cuda_executor_for(coordinator.duplex)
            message = ""
            try:
                out_frames, text_piece = await loop.run_in_executor(
                    cuda.executor, coordinator.duplex.step_audio, frame
                )
            except Exception as exc:
                message = f"Duplex 运行出错，已释放显存，请挂断后重新连接：{exc}"
            if message:
                self._failed = message
                self._ready = False
                _report(message)
                return
            if text_piece and on_text is not None:
                try:
                    on_text(text_piece)
                except Exception:
                    pass
            if on_step is not None:
                try:
                    on_step()
                except Exception:
                    pass
            for sr, pcm in out_frames:
                arr = np.asarray(pcm, dtype=np.float32).reshape(1, -1)
                await self._out_queue.put((sr, arr))

        async def emit(self) -> tuple[int, np.ndarray] | None:
            try:
                return await asyncio.wait_for(self._out_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                return None

        def shutdown(self) -> None:
            while not self._out_queue.empty():
                try:
                    self._out_queue.get_nowait()
                except Exception:
                    break

    return _DuplexWebRTCHandler()


def build_gradio_app(
    coordinator: ModelCoordinator,
    *,
    hf_token: str | None = None,
    header_html: str | None = None,
) -> Any:
    """Construct the unified Gradio Blocks app (Coach + Duplex + Session History).

    ``header_html`` is rendered above the tabs (the avatar launcher uses it to link the
    new VRM frontend while keeping this classic UI as the fallback entry).
    """
    import gradio as gr  # type: ignore[import-not-found]
    from fastrtc import ReplyOnPause, WebRTC  # type: ignore[import-not-found]

    rtc_config = build_rtc_configuration(hf_token=hf_token)
    scenario_choices = [(s.label_zh, s.key) for s in SCENARIOS.values()]
    voice_choices = [(label, key) for key, label in KOKORO_VOICES.items()]
    config_text = format_config_summary(coordinator.config, str(coordinator.paths.root_dir))

    def _coach_webrtc_reply(audio: tuple[int, np.ndarray]):
        coordinator.ensure_coach_ready()
        for sample_rate, chunk in coordinator.coach.stream_reply_for_audio(audio):
            arr = np.asarray(chunk, dtype=np.float32).reshape(1, -1)
            yield (sample_rate, arr)

    def _apply_coach_settings(scenario_key: str, voice: str, speed: float) -> tuple[str, str]:
        coordinator.coach.set_voice(voice, speed=speed)
        if scenario_key != coordinator.coach.session.scenario_key and not coordinator.coach.session.turns:
            coordinator.coach.reset_session(scenario_key)
        return _format_transcript_markdown(coordinator), _format_silent_counter(coordinator)

    def _coach_opener(scenario_key: str, voice: str, speed: float):
        coordinator.ensure_coach_ready()
        coordinator.coach.set_voice(voice, speed=speed)
        if not coordinator.coach.session.turns:
            coordinator.coach.reset_session(scenario_key)
        _text, audio = coordinator.coach.opener_audio()
        return (
            audio,
            _format_transcript_markdown(coordinator),
            _format_silent_counter(coordinator),
        )

    def _coach_fallback_audio(audio: tuple[int, np.ndarray] | None, voice: str, speed: float):
        if audio is None:
            return (
                None,
                _format_transcript_markdown(coordinator),
                _format_silent_counter(coordinator),
            )
        coordinator.ensure_coach_ready()
        coordinator.coach.set_voice(voice, speed=speed)
        _user_text, _reply_text, reply_audio = coordinator.coach.respond_audio_blocking(audio)
        return (
            reply_audio,
            _format_transcript_markdown(coordinator),
            _format_silent_counter(coordinator),
        )

    def _coach_text_turn(user_text: str, voice: str, speed: float):
        if not (user_text or "").strip():
            return (
                "",
                None,
                _format_transcript_markdown(coordinator),
                _format_silent_counter(coordinator),
            )
        coordinator.ensure_coach_ready()
        coordinator.coach.set_voice(voice, speed=speed)
        _reply, reply_audio = coordinator.coach.respond_text_blocking(user_text)
        return (
            "",
            reply_audio,
            _format_transcript_markdown(coordinator),
            _format_silent_counter(coordinator),
        )

    def _coach_finish_review():
        report = coordinator.finish_coach_and_review(save=True)
        saved_msg = (
            f"✅ 复盘报告已保存到：`{report.saved_path}`"
            if report.saved_path
            else "✅ 复盘报告已生成"
        )
        choices = _session_file_choices(coordinator)
        return (
            saved_msg,
            report.markdown,
            _format_transcript_markdown(coordinator),
            _format_silent_counter(coordinator),
            gr.Dropdown(choices=choices, value=choices[0] if choices else None),
        )

    def _coach_reset(scenario_key: str, voice: str, speed: float):
        coordinator.coach.set_voice(voice, speed=speed)
        coordinator.coach.reset_session(scenario_key)
        return (
            "🔄 已开启新的 Coach 练习会话。",
            "",
            _format_transcript_markdown(coordinator),
            _format_silent_counter(coordinator),
        )

    def _duplex_reset(scenario_key: str):
        coordinator.duplex.reset_stream(scenario_key=scenario_key)
        return "🔄 已清空全双工录音缓冲，可开始新一轮实时对话。", ""

    def _duplex_finish_review(scenario_key: str):
        if not coordinator.duplex.recorder.has_audio():
            return "⚠️ 当前还没有录到全双工对话音频，请先开始对话再生成复盘。", "", gr.update()
        report = coordinator.finish_duplex_and_review(scenario_key=scenario_key, save=True)
        saved_msg = (
            f"✅ Duplex 复盘报告已保存到：`{report.saved_path}`"
            if report.saved_path
            else "✅ Duplex 复盘报告已生成"
        )
        choices = _session_file_choices(coordinator)
        return (
            saved_msg,
            report.markdown,
            gr.Dropdown(choices=choices, value=choices[0] if choices else None),
        )

    with gr.Blocks(title="oral-coach · 开源英语口语陪练") as demo:
        gr.Markdown(
            "# 🎙️ oral-coach · 开源英语口语陪练\n"
            "全免费开源权重 · Colab 一键运行 · 支持 **Coach 分段纠错** 与 **Duplex 全双工反应训练**"
        )
        if header_html:
            gr.HTML(header_html)
        with gr.Accordion("当前 GPU 与模型配置详情", open=False):
            gr.Code(value=config_text, language=None, label="RuntimeConfig")

        with gr.Tabs():
            # ==================== TAB 1: COACH MODE ====================
            with gr.Tab("🗣️ Coach 模式（主力 · 分段纠错）"):
                with gr.Row():
                    scenario_dd = gr.Dropdown(
                        choices=scenario_choices,
                        value=coordinator.coach.session.scenario_key or DEFAULT_SCENARIO_KEY,
                        label="练习场景",
                    )
                    voice_dd = gr.Dropdown(
                        choices=voice_choices,
                        value=coordinator.coach.voice,
                        label="Kokoro 音色",
                    )
                    speed_sl = gr.Slider(
                        minimum=0.8,
                        maximum=1.25,
                        step=0.05,
                        value=coordinator.coach.speed,
                        label="语速",
                    )

                with gr.Row():
                    with gr.Column(scale=5):
                        gr.Markdown(
                            "### 1. 实时语音对话（FastRTC WebRTC · 支持随时开口打断）\n"
                            "点击下方按钮授权浏览器麦克风，说完自然停顿即自动回复；Emma 说话时你可以随时插话打断。"
                        )
                        coach_webrtc = WebRTC(
                            label="Coach 实时麦克风（可打断）",
                            mode="send-receive",
                            modality="audio",
                            rtc_configuration=rtc_config,
                        )
                        coach_webrtc.stream(
                            fn=ReplyOnPause(
                                _coach_webrtc_reply,
                                can_interrupt=True,
                            ),
                            inputs=[coach_webrtc],
                            outputs=[coach_webrtc],
                            time_limit=1800,
                        )

                        with gr.Row():
                            opener_btn = gr.Button("👋 让 Emma 先开场", variant="secondary")
                            refresh_btn = gr.Button("🔄 刷新实时转写", variant="secondary")

                        coach_audio_out = gr.Audio(
                            label="Emma 语音播报（开场白 / 备用录音 / 文本测试）",
                            autoplay=True,
                        )

                        with gr.Accordion("🛠️ 备用按键麦克风 / 文本测试（若网络拦截 WebRTC）", open=False):
                            fallback_mic = gr.Audio(
                                sources=["microphone"],
                                type="numpy",
                                label="按住/点击录制一句英文",
                            )
                            fallback_send_btn = gr.Button("发送语音", variant="primary")
                            with gr.Row():
                                text_input = gr.Textbox(
                                    placeholder="也可直接输入英文测试 LLM + Kokoro + 复盘...",
                                    label="英文文本输入",
                                    scale=4,
                                )
                                text_send_btn = gr.Button("发送文本", scale=1)

                    with gr.Column(scale=5):
                        silent_status = gr.Markdown(value=_format_silent_counter(coordinator))
                        transcript_md = gr.Markdown(
                            value=_format_transcript_markdown(coordinator),
                            label="实时对话记录",
                        )
                        with gr.Row():
                            finish_coach_btn = gr.Button("📝 结束并复盘", variant="primary")
                            reset_coach_btn = gr.Button("🆕 开启新会话", variant="secondary")

                coach_review_status = gr.Markdown("")
                coach_review_md = gr.Markdown("")

            # ==================== TAB 2: DUPLEX MODE ====================
            with gr.Tab("⚡ Duplex 模式（全双工 · 练临场反应）"):
                duplex_scenario_dd = gr.Dropdown(
                    choices=scenario_choices,
                    value=DEFAULT_SCENARIO_KEY,
                    label="复盘参考场景（PersonaPlex 同时用作角色设定）",
                )
                if not coordinator.config.duplex.enabled:
                    gr.Markdown(
                        "### ⚠️ Duplex 模式已自动禁用\n\n"
                        f"> {coordinator.config.duplex.disabled_reason}\n\n"
                        "请切换到 **Coach 模式** 练习，或在 Colab 运行时更换为 **L4 / A100 / H100**。"
                    )
                    duplex_review_status = gr.Markdown("")
                    duplex_review_md = gr.Markdown("")
                else:
                    gr.Markdown(
                        f"### 全双工实时对话：`{coordinator.config.duplex.repo_id}` ({coordinator.config.duplex.quantization})\n"
                        "- 双方可同时说话、自然抢话、随时打断（约 160–200ms 语音到语音延迟）。\n"
                        + (
                            "- **L4 / 40GB 显存保护**：开启全双工时会自动卸载 Coach 模型释放显存；点击「结束并复盘」时再自动卸载全双工并调用 Whisper + LLM 生成复盘。"
                            if coordinator.config.unload_on_mode_switch
                            else "- 当前显存充足，可流畅运行全双工与复盘。"
                        )
                    )
                    if coordinator.config.duplex.realtime_note:
                        gr.Markdown(f"> ⚠️ **实时性提示**：{coordinator.config.duplex.realtime_note}")
                    duplex_webrtc = WebRTC(
                        label="Duplex 全双工麦克风（实时抢话/打断）",
                        mode="send-receive",
                        modality="audio",
                        rtc_configuration=rtc_config,
                    )
                    duplex_webrtc.stream(
                        fn=_make_duplex_stream_handler(coordinator),
                        inputs=[duplex_webrtc],
                        outputs=[duplex_webrtc],
                        time_limit=1800,
                    )
                    with gr.Row():
                        finish_duplex_btn = gr.Button(
                            "📝 结束全双工并生成复盘（Whisper + LLM）",
                            variant="primary",
                        )
                        reset_duplex_btn = gr.Button("🔄 清空录音开启新一轮", variant="secondary")
                        perf_btn = gr.Button("⏱️ 刷新实时性", variant="secondary")
                    duplex_perf_md = gr.Markdown(_format_duplex_perf(coordinator))
                    duplex_review_status = gr.Markdown("")
                    duplex_review_md = gr.Markdown("")

            # ==================== TAB 3: HISTORY ====================
            with gr.Tab("📚 历史复盘报告"):
                initial_choices = _session_file_choices(coordinator)
                with gr.Row():
                    history_dd = gr.Dropdown(
                        choices=initial_choices,
                        value=initial_choices[0] if initial_choices else None,
                        label=f"已保存复盘文件（目录：{coordinator.paths.sessions_dir}）",
                        scale=4,
                    )
                    history_refresh_btn = gr.Button("🔄 刷新列表", scale=1)
                history_md = gr.Markdown(
                    value=_read_session_file(initial_choices[0] if initial_choices else None)
                )

        # ---- Event bindings ----
        for ctrl in (scenario_dd, voice_dd, speed_sl):
            ctrl.change(
                fn=_apply_coach_settings,
                inputs=[scenario_dd, voice_dd, speed_sl],
                outputs=[transcript_md, silent_status],
            )

        opener_btn.click(
            fn=_coach_opener,
            inputs=[scenario_dd, voice_dd, speed_sl],
            outputs=[coach_audio_out, transcript_md, silent_status],
        )
        refresh_btn.click(
            fn=lambda: (_format_transcript_markdown(coordinator), _format_silent_counter(coordinator)),
            outputs=[transcript_md, silent_status],
        )
        fallback_send_btn.click(
            fn=_coach_fallback_audio,
            inputs=[fallback_mic, voice_dd, speed_sl],
            outputs=[coach_audio_out, transcript_md, silent_status],
        )
        text_send_btn.click(
            fn=_coach_text_turn,
            inputs=[text_input, voice_dd, speed_sl],
            outputs=[text_input, coach_audio_out, transcript_md, silent_status],
        )
        finish_coach_btn.click(
            fn=_coach_finish_review,
            outputs=[
                coach_review_status,
                coach_review_md,
                transcript_md,
                silent_status,
                history_dd,
            ],
        )
        reset_coach_btn.click(
            fn=_coach_reset,
            inputs=[scenario_dd, voice_dd, speed_sl],
            outputs=[coach_review_status, coach_review_md, transcript_md, silent_status],
        )

        if coordinator.config.duplex.enabled:
            finish_duplex_btn.click(
                fn=_duplex_finish_review,
                inputs=[duplex_scenario_dd],
                outputs=[duplex_review_status, duplex_review_md, history_dd],
            )
            perf_btn.click(fn=lambda: _format_duplex_perf(coordinator), outputs=[duplex_perf_md])
            reset_duplex_btn.click(
                fn=_duplex_reset,
                inputs=[duplex_scenario_dd],
                outputs=[duplex_review_status, duplex_review_md],
            )

        def _refresh_history():
            choices = _session_file_choices(coordinator)
            latest = choices[0] if choices else None
            return gr.Dropdown(choices=choices, value=latest), _read_session_file(latest)

        history_dd.change(fn=_read_session_file, inputs=[history_dd], outputs=[history_md])
        history_refresh_btn.click(
            fn=_refresh_history,
            outputs=[history_dd, history_md],
        )

    return demo


def launch_ui(
    coordinator: ModelCoordinator,
    *,
    share: bool = True,
    hf_token: str | None = None,
    server_port: int | None = None,
    debug: bool = False,
) -> Any:
    """Launch the Gradio web UI using Gradio's built-in `share=True` link only.

    Raises :class:`oral_coach.share_link.ShareLinkError` (instead of Gradio's silent
    "Could not create share link") when ``share=True`` yields no public URL.
    """
    from oral_coach.share_link import prepare_share_binary, require_share_url

    demo = build_gradio_app(coordinator, hf_token=hf_token)
    demo.queue()
    if share:
        prepare_share_binary()
    result = demo.launch(
        share=share,
        server_port=server_port,
        show_error=True,
        prevent_thread_lock=True,
    )
    require_share_url(demo, share)
    if debug or not _running_in_notebook():
        demo.block_thread()
    return result


def _running_in_notebook() -> bool:
    """Colab/Jupyter keep serving in the background; plain scripts must block."""
    import sys

    try:
        from gradio.utils import ipython_check  # type: ignore[import-not-found]

        return bool(ipython_check() or getattr(sys, "ps1", sys.flags.interactive))
    except Exception:
        return False
