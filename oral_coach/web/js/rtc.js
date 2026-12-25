// Minimal FastRTC WebRTC client (custom-frontend protocol of fastrtc's Stream.mount):
//   POST <base>/webrtc/offer  {sdp, type: "offer", webrtc_id}  ->  {sdp, type: "answer"}
// plus a "text" data channel on which FastRTC sends {"type": "log"|"error"|"warning", "data": ...}.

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
  constructor({ offerUrl, rtcConfig, onTrack, onMessage, onState }) {
    this.offerUrl = offerUrl;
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
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error("当前浏览器不支持麦克风（需 HTTPS 链接 + 现代浏览器）");
    }
    this.localStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });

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

    const res = await fetch(this.offerUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        sdp: pc.localDescription.sdp,
        type: pc.localDescription.type,
        webrtc_id: this.webrtcId,
      }),
    });
    if (!res.ok) throw new Error(`WebRTC 握手失败（HTTP ${res.status}）`);
    const answer = await res.json();
    if (answer.status === "failed") {
      const err = answer.meta && answer.meta.error;
      throw new Error(
        err === "concurrency_limit_reached"
          ? "已有一个通话在进行（并发上限），请先挂断其它页面再试"
          : `WebRTC 握手失败：${err || "unknown"}`,
      );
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
