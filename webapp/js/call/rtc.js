// Minimal FastRTC WebRTC client (custom-frontend protocol of fastrtc's Stream.mount):
//   POST <base>/webrtc/offer  {sdp, type: "offer", webrtc_id}  ->  {sdp, type: "answer"}
// plus a "text" data channel on which FastRTC sends {"type": "log"|"error"|"warning", "data": ...}.
// v4: the offer goes cross-origin to the Colab engine with `Authorization: Bearer` (headers()),
// and errors carry a code (mic_denied / mic_unsupported / rtc_offer / rtc_busy) for the UI.

function randomId() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID().replace(/-/g, "").slice(0, 16);
  return Math.random().toString(36).slice(2, 12) + Date.now().toString(36);
}

function waitForIceGathering(pc, timeoutMs) {
  if (pc.iceGatheringState === "complete") return Promise.resolve();
  return new Promise((resolve) => {
    const timer = setTimeout(done, timeoutMs);
    function done() {
      clearTimeout(timer);
      pc.removeEventListener("icegatheringstatechange", check);
      resolve();
    }
    function check() {
      if (pc.iceGatheringState === "complete") done();
    }
    pc.addEventListener("icegatheringstatechange", check);
  });
}

export class RtcSession {
  constructor({ offerUrl, rtcConfig, onTrack, onMessage, onState, headers = () => ({}), stream = null }) {
    this.offerUrl = offerUrl;
    this.headers = headers;
    this.presetStream = stream;
    this.rtcConfig = rtcConfig || {};
    this.onTrack = onTrack || (() => {});
    this.onMessage = onMessage || (() => {});
    this.onState = onState || (() => {});
    this.pc = null;
    this.dc = null;
    this.localStream = null;
    this.webrtcId = randomId();
    this.closed = false;
  }

  async start() {
    if (this.presetStream) this.localStream = this.presetStream;
    else {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw Object.assign(new Error("当前浏览器不支持麦克风（需 HTTPS 链接 + 现代浏览器）"), { code: "mic_unsupported" });
      }
      try {
        this.localStream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        });
      } catch (e) {
        throw Object.assign(new Error("麦克风被拒绝了"), { code: "mic_denied", cause: e });
      }
    }
    if (this.closed) { this.localStream.getTracks().forEach((t) => t.stop()); throw Object.assign(new Error("已取消"), { code: "cancelled" }); }

    const pc = new RTCPeerConnection(this.rtcConfig);
    this.pc = pc;
    this.localStream.getTracks().forEach((t) => pc.addTrack(t, this.localStream));

    pc.addEventListener("track", (ev) => {
      const stream = ev.streams && ev.streams[0] ? ev.streams[0] : new MediaStream([ev.track]);
      this.onTrack(stream);
    });
    pc.addEventListener("connectionstatechange", () => this.onState(pc.connectionState));

    this.dc = pc.createDataChannel("text");
    this.dc.addEventListener("message", (ev) => {
      let msg = ev.data;
      try {
        msg = JSON.parse(ev.data);
      } catch (_) {}
      this.onMessage(msg);
    });

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    await waitForIceGathering(pc, 5000);

    let res;
    try {
      res = await fetch(this.offerUrl, {
      method: "POST",
      mode: "cors",
      credentials: "omit",
      headers: { "Content-Type": "application/json", ...(await this.headers()) },
      body: JSON.stringify({
        sdp: pc.localDescription.sdp,
        type: pc.localDescription.type,
        webrtc_id: this.webrtcId,
      }),
      });
    } catch (e) {
      throw Object.assign(new Error("WebRTC 握手失败：连不上引擎"), { code: "rtc_offer" });
    }
    if (!res.ok) throw Object.assign(new Error(`WebRTC 握手失败（HTTP ${res.status}）`), { code: res.status === 401 ? "unauthorized" : "rtc_offer", status: res.status });
    const answer = await res.json();
    if (answer.status === "failed") {
      const err = answer.meta && answer.meta.error;
      throw Object.assign(new Error(
        err === "concurrency_limit_reached"
          ? "已有一个通话在进行（并发上限），请先挂断其它页面再试"
          : `WebRTC 握手失败：${err || "unknown"}`,
      ), { code: err === "concurrency_limit_reached" ? "rtc_busy" : "rtc_offer" });
    }
    await pc.setRemoteDescription(answer);
    return this;
  }

  setMuted(muted) {
    if (!this.localStream) return;
    this.localStream.getAudioTracks().forEach((t) => (t.enabled = !muted));
  }

  stop() {
    this.closed = true;
    try {
      if (this.dc) this.dc.close();
    } catch (_) {}
    if (this.pc) {
      this.pc.getSenders().forEach((s) => s.track && s.track.stop());
      try {
        this.pc.close();
      } catch (_) {}
    }
    if (this.localStream) this.localStream.getTracks().forEach((t) => t.stop());
    this.pc = null;
    this.dc = null;
    this.localStream = null;
  }
}
