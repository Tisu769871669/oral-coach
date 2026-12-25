// VRM avatar stage: three.js + @pixiv/three-vrm (VRM 0.x and 1.0), all served locally from
// static/vendor/ (no CDN). Idle life (blink, breathing, sway, gaze), emotion expressions and
// audio-driven mouth. Owns its own <canvas> + WebGL context; dispose() releases everything.

import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { VRMLoaderPlugin, VRMUtils } from "@pixiv/three-vrm";

// Emotion -> VRM expression weights (canonical VRM 1.0 preset names).
const EMOTION_PRESETS = {
  neutral: {},
  happy: { happy: 0.8 },
  relaxed: { relaxed: 0.65 },
  thinking: { relaxed: 0.2 },
  surprised: { surprised: 0.85 },
  sad: { sad: 0.7 },
  embarrassed: { happy: 0.3, sad: 0.25 },
  speechless: { relaxed: 0.1, sad: 0.15 },
};

// Candidate expression names per canonical key. three-vrm already maps VRM 0.x presets
// (joy/sorrow/fun/a/i/u/e/o/blink) to the VRM 1.0 names; the rest covers VRoid custom clips.
const EXPRESSION_ALIASES = {
  happy: ["happy", "joy", "Joy", "Fcl_ALL_Joy"],
  relaxed: ["relaxed", "fun", "Fun", "Fcl_ALL_Fun"],
  surprised: ["surprised", "Surprised", "Fcl_ALL_Surprised"],
  sad: ["sad", "sorrow", "Sorrow", "Fcl_ALL_Sorrow"],
  angry: ["angry", "Angry", "Fcl_ALL_Angry"],
  blink: ["blink", "Blink", "Fcl_EYE_Close"],
  aa: ["aa", "a", "A", "Fcl_MTH_A"],
  ih: ["ih", "i", "I", "Fcl_MTH_I"],
  ou: ["ou", "u", "U", "Fcl_MTH_U"],
  ee: ["ee", "e", "E", "Fcl_MTH_E"],
  oh: ["oh", "o", "O", "Fcl_MTH_O"],
};
const EMOTION_KEYS = ["happy", "relaxed", "surprised", "sad", "angry"];
const MOUTH_KEYS = ["aa", "ih", "ou", "ee", "oh"];

function lerp(a, b, t) {
  return a + (b - a) * t;
}
function damp(current, target, rate, dt) {
  return lerp(current, target, 1 - Math.exp(-rate * dt));
}
function rand(a, b) {
  return a + Math.random() * (b - a);
}

export class AvatarStage {
  constructor(host, { meter = null, getMouth = null } = {}) {
    this.kind = "vrm";
    this.host = host;
    this.meter = meter;
    this.disposed = false;
    const canvas = document.createElement("canvas");
    canvas.className = "avatar-canvas";
    canvas.dataset.renderer = "vrm";
    host.appendChild(canvas);
    this.canvas = canvas;
    this.getMouth = getMouth || ((dt) => (this.meter ? this.meter.update(dt) : null));
    this.vrm = null;
    this.exprNames = {};
    this.motion = { energy: 1, blink_rate: 1, head_tilt: 0.6 };
    this.defaultEmotion = "neutral";
    this.emotion = "neutral";
    this.emotionUntil = 0;
    this.activity = "idle"; // idle | listening | user_speaking | thinking | speaking
    this.weights = {};
    this.loadToken = 0;
    this.headY = 1.35;

    this.renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, powerPreference: "high-performance" });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.setClearColor(0x000000, 0);

    this.scene = new THREE.Scene();
    this.camera = new THREE.PerspectiveCamera(28, 1, 0.05, 20);
    this.camera.position.set(0, 1.3, 1.8);

    // Soft three-point lighting; rim light takes the character's theme colour.
    this.hemi = new THREE.HemisphereLight(0xffffff, 0xd8d0e8, 1.25);
    this.key = new THREE.DirectionalLight(0xffffff, 1.9);
    this.key.position.set(0.8, 2.2, 2.4);
    this.fill = new THREE.DirectionalLight(0xfff3ea, 0.55);
    this.fill.position.set(-1.6, 1.4, 1.5);
    this.rim = new THREE.DirectionalLight(0xffffff, 1.1);
    this.rim.position.set(-0.6, 2.0, -2.2);
    this.scene.add(this.hemi, this.key, this.fill, this.rim);

    this.lookTarget = new THREE.Object3D();
    this.scene.add(this.lookTarget);
    this.gaze = new THREE.Vector2(0, 0);
    this.gazeGoal = new THREE.Vector2(0, 0);
    this.nextSaccade = 0;
    this.nextBlink = 1.5;
    this.blinkT = -1;
    this.blinksLeft = 0;

    this.clock = new THREE.Clock();
    this.elapsed = 0;
    this._resize = this._resize.bind(this);
    window.addEventListener("resize", this._resize);
    if (window.ResizeObserver) {
      this._ro = new ResizeObserver(this._resize);
      this._ro.observe(canvas);
    }
    this._resize();
    this.renderer.setAnimationLoop(() => this._frame());
  }

  /** Stop the render loop and free the scene, the WebGL context, the canvas and the meter. */
  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    this.loadToken++;
    this.renderer.setAnimationLoop(null);
    window.removeEventListener("resize", this._resize);
    if (this._ro) this._ro.disconnect();
    if (this.vrm) {
      this.scene.remove(this.vrm.scene);
      VRMUtils.deepDispose(this.vrm.scene);
      this.vrm = null;
    }
    this.renderer.dispose();
    this.renderer.forceContextLoss();
    this.canvas.remove();
    if (this.meter) this.meter.dispose();
    this.meter = null;
  }

  /** Called when a conversation starts: a short happy look (VRMs have no wave motion). */
  greet() {
    this.setEmotion("happy", 2.5);
  }

  /** Something went wrong (backend error): look a little sad for a moment. */
  react(kind) {
    if (kind === "error") this.setEmotion("sad", 3);
  }

  setTheme(theme) {
    if (!theme) return;
    const rim = new THREE.Color(theme.primary || "#ffffff");
    this.rim.color.copy(rim).lerp(new THREE.Color(0xffffff), 0.35);
    this.hemi.groundColor.copy(new THREE.Color(theme.secondary || "#dddddd")).lerp(new THREE.Color(0xffffff), 0.4);
  }

  setPersonality({ motion, default_emotion } = {}) {
    this.motion = { energy: 1, blink_rate: 1, head_tilt: 0.6, ...(motion || {}) };
    this.defaultEmotion = default_emotion || "neutral";
  }

  /** Load (or swap to) a VRM. Resolves with {meta, version}. */
  async load(url, onProgress) {
    const token = ++this.loadToken;
    const loader = new GLTFLoader();
    loader.register((parser) => new VRMLoaderPlugin(parser));
    const gltf = await loader.loadAsync(url, (ev) => {
      if (onProgress && ev.total) onProgress(ev.loaded / ev.total);
    });
    const vrm = gltf.userData.vrm;
    if (!vrm) throw new Error("文件不是有效的 VRM（缺少 VRM / VRMC_vrm 扩展）");
    if (token !== this.loadToken || this.disposed) {
      VRMUtils.deepDispose(gltf.scene);
      return null; // a newer load (or dispose) superseded this one
    }

    VRMUtils.removeUnnecessaryVertices(gltf.scene);
    if (VRMUtils.combineSkeletons) VRMUtils.combineSkeletons(gltf.scene);
    else if (VRMUtils.removeUnnecessaryJoints) VRMUtils.removeUnnecessaryJoints(gltf.scene);
    VRMUtils.rotateVRM0(vrm); // VRM 0.x faces -Z; turn it to face the camera like VRM 1.0
    vrm.scene.traverse((obj) => {
      obj.frustumCulled = false;
    });

    if (this.vrm) {
      this.scene.remove(this.vrm.scene);
      VRMUtils.deepDispose(this.vrm.scene);
    }
    this.vrm = vrm;
    this.scene.add(vrm.scene);
    if (vrm.lookAt) vrm.lookAt.target = this.lookTarget;

    this._resolveExpressions();
    this.weights = {};
    this._applyRestPose(0);
    vrm.update(0);
    vrm.scene.updateMatrixWorld(true);
    const head = vrm.humanoid && vrm.humanoid.getRawBoneNode("head");
    if (head) {
      const p = new THREE.Vector3();
      head.getWorldPosition(p);
      this.headY = p.y;
    }
    this._frameCamera();

    const meta = vrm.meta || {};
    return {
      version: meta.metaVersion || (vrm.meta && vrm.meta.specVersion) || "unknown",
      name: meta.name || meta.title || "",
      expressions: Object.keys(this.exprNames).filter((k) => this.exprNames[k]),
    };
  }

  _resolveExpressions() {
    const mgr = this.vrm.expressionManager;
    this.exprNames = {};
    for (const [key, candidates] of Object.entries(EXPRESSION_ALIASES)) {
      this.exprNames[key] = null;
      if (!mgr) continue;
      for (const name of candidates) {
        if (mgr.getExpression(name)) {
          this.exprNames[key] = name;
          break;
        }
      }
    }
  }

  setEmotion(emotion, holdSeconds = 6) {
    this.emotion = EMOTION_PRESETS[emotion] ? emotion : "neutral";
    this.emotionUntil = this.elapsed + holdSeconds;
  }

  setActivity(activity) {
    this.activity = activity || "idle";
    if (this.activity === "thinking") this.nextSaccade = 0; // look away to think
  }

  _resize() {
    const w = this.canvas.clientWidth || 1;
    const h = this.canvas.clientHeight || 1;
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
    this._frameCamera();
  }

  /** Bust-up framing: head + shoulders + chest, wider on portrait screens. */
  _frameCamera() {
    const fovHalf = THREE.MathUtils.degToRad(this.camera.fov / 2);
    // headY is the head *bone* (skull base); hair top sits ~0.25 m above it.
    const halfHeight = 0.42; // metres visible above/below the framing centre
    const halfWidth = 0.36;
    const distV = halfHeight / Math.tan(fovHalf);
    const distH = halfWidth / (Math.tan(fovHalf) * Math.max(this.camera.aspect, 0.1));
    const dist = Math.max(distV, distH);
    const centreY = this.headY - 0.1;
    this.camera.position.set(0, centreY + 0.04, dist);
    this.camera.lookAt(0, centreY, 0);
    this.cameraBase = this.camera.position.clone();
  }

  _bone(name) {
    return this.vrm && this.vrm.humanoid ? this.vrm.humanoid.getNormalizedBoneNode(name) : null;
  }

  _applyRestPose(t) {
    // Arms down from the T-pose (normalized humanoid space, model faces +Z).
    const e = this.motion.energy || 1;
    const swing = Math.sin(t * 0.9) * 0.02 * e;
    const lUpper = this._bone("leftUpperArm");
    const rUpper = this._bone("rightUpperArm");
    const lLower = this._bone("leftLowerArm");
    const rLower = this._bone("rightLowerArm");
    if (lUpper) lUpper.rotation.set(0.05, 0, -1.2 + swing);
    if (rUpper) rUpper.rotation.set(0.05, 0, 1.2 - swing);
    if (lLower) lLower.rotation.set(0, -0.25, -0.08);
    if (rLower) rLower.rotation.set(0, 0.25, 0.08);
    const lHand = this._bone("leftHand");
    const rHand = this._bone("rightHand");
    if (lHand) lHand.rotation.set(0, 0, -0.1);
    if (rHand) rHand.rotation.set(0, 0, 0.1);
  }

  _frame() {
    if (this.disposed) return;
    const dt = Math.min(this.clock.getDelta(), 0.1);
    this.elapsed += dt;
    const t = this.elapsed;
    const vrm = this.vrm;
    if (vrm) {
      const mouth = this.getMouth(dt) || { volume: 0 };
      const speaking = (mouth.volume || 0) > 0.05;
      this._animateBody(t, dt, mouth.volume || 0);
      this._animateGaze(t, dt);
      this._animateFace(t, dt, mouth, speaking);
      vrm.update(dt);
    }
    this.renderer.render(this.scene, this.camera);
  }

  _animateBody(t, dt, volume) {
    const e = this.motion.energy || 1;
    const tiltAmt = this.motion.head_tilt ?? 0.6;
    this._applyRestPose(t);

    const breath = Math.sin(t * ((2 * Math.PI) / 4.2));
    const spine = this._bone("spine");
    const chest = this._bone("chest") || this._bone("upperChest");
    const neck = this._bone("neck");
    const head = this._bone("head");
    const lShoulder = this._bone("leftShoulder");
    const rShoulder = this._bone("rightShoulder");

    if (spine) {
      spine.rotation.x = breath * 0.012;
      spine.rotation.z = Math.sin(t * 0.55) * 0.022 * e;
      spine.rotation.y = Math.sin(t * 0.33 + 1.3) * 0.03 * e;
    }
    if (chest) chest.rotation.x = breath * 0.018;
    if (lShoulder) lShoulder.rotation.z = -breath * 0.015;
    if (rShoulder) rShoulder.rotation.z = breath * 0.015;

    // Head follows gaze a little, tilts when thinking, nods softly while talking.
    const thinking = this.activity === "thinking" || this.emotion === "thinking";
    const tiltGoal = thinking ? 0.12 * (0.5 + tiltAmt) : Math.sin(t * 0.4) * 0.03 * tiltAmt;
    this._tilt = damp(this._tilt || 0, tiltGoal, 3, dt);
    this._nod = damp(this._nod || 0, volume * 0.07, 10, dt);
    if (neck) {
      neck.rotation.y = this.gaze.x * 0.25;
      neck.rotation.x = -this.gaze.y * 0.15 + this._nod * 0.5;
    }
    if (head) {
      head.rotation.y = this.gaze.x * 0.3 + Math.sin(t * 0.7) * 0.02 * e;
      head.rotation.x = -this.gaze.y * 0.2 + this._nod;
      head.rotation.z = this._tilt;
    }

    // Gentle camera drift for a "live video" feel.
    if (this.cameraBase) {
      this.camera.position.x = this.cameraBase.x + Math.sin(t * 0.23) * 0.01;
      this.camera.position.y = this.cameraBase.y + Math.sin(t * 0.31) * 0.006;
    }
  }

  _animateGaze(t, dt) {
    if (t >= this.nextSaccade) {
      const e = this.motion.energy || 1;
      if (this.activity === "thinking") {
        this.gazeGoal.set(rand(0.25, 0.45) * (Math.random() < 0.5 ? -1 : 1), rand(0.2, 0.35));
        this.nextSaccade = t + rand(1.2, 2.2);
      } else if (this.activity === "user_speaking" || this.activity === "listening") {
        this.gazeGoal.set(rand(-0.05, 0.05), rand(-0.03, 0.04)); // attentive eye contact
        this.nextSaccade = t + rand(1.5, 3.5);
      } else {
        const away = Math.random() < 0.3;
        this.gazeGoal.set(
          away ? rand(-0.3, 0.3) * e : rand(-0.08, 0.08),
          away ? rand(-0.12, 0.15) : rand(-0.04, 0.05),
        );
        this.nextSaccade = t + rand(1.2, 4.0) / Math.max(0.5, e);
      }
    }
    this.gaze.x = damp(this.gaze.x, this.gazeGoal.x, 9, dt);
    this.gaze.y = damp(this.gaze.y, this.gazeGoal.y, 9, dt);
    const cam = this.camera.position;
    this.lookTarget.position.set(cam.x + this.gaze.x * 1.2, cam.y + this.gaze.y * 1.2, cam.z);
  }

  _animateFace(t, dt, mouth, speaking) {
    const mgr = this.vrm.expressionManager;
    if (!mgr) return;

    // Emotion: hold the latest cue, then relax back to the character's resting mood.
    let emotion = this.emotion;
    if (t > this.emotionUntil && !speaking) emotion = this.defaultEmotion;
    const preset = EMOTION_PRESETS[emotion] || {};
    const resting = emotion === this.defaultEmotion && t > this.emotionUntil;
    const emotionScale = (resting ? 0.35 : 1) * (speaking ? 0.7 : 1);

    const goals = {};
    for (const key of EMOTION_KEYS) goals[key] = (preset[key] || 0) * emotionScale;

    // Blink scheduler (suppressed while smiling hard: many VRoid "happy" faces close the eyes).
    const rate = this.motion.blink_rate || 1;
    if (this.blinkT < 0 && t >= this.nextBlink) {
      this.blinkT = 0;
      this.blinksLeft = Math.random() < 0.15 ? 2 : 1; // occasional double blink
    }
    let blink = 0;
    if (this.blinkT >= 0) {
      this.blinkT += dt;
      const d = 0.16;
      if (this.blinkT < d) {
        blink = Math.sin((this.blinkT / d) * Math.PI);
      } else {
        this.blinkT = -1;
        this.blinksLeft -= 1;
        this.nextBlink = this.blinksLeft > 0 ? t + 0.08 : t + rand(2.0, 6.0) / rate;
      }
    }
    goals.blink = blink * (1 - Math.min(1, (goals.happy || 0) * 1.2));

    for (const key of [...EMOTION_KEYS, "blink"]) {
      const name = this.exprNames[key];
      if (!name) continue;
      const rateK = key === "blink" ? 40 : 6;
      const cur = this.weights[key] || 0;
      const next = key === "blink" ? goals[key] : damp(cur, goals[key] || 0, rateK, dt);
      this.weights[key] = next;
      mgr.setValue(name, next);
    }

    // Mouth straight from the lip-sync analyser (already smoothed there).
    for (const key of MOUTH_KEYS) {
      const name = this.exprNames[key];
      if (!name) continue;
      mgr.setValue(name, Math.min(1, mouth[key] || 0));
    }
  }

  debugState() {
    return {
      kind: this.kind,
      loaded: !!this.vrm,
      expressions: this.exprNames,
      weights: { ...this.weights },
      emotion: this.emotion,
      activity: this.activity,
      headY: this.headY,
    };
  }
}
