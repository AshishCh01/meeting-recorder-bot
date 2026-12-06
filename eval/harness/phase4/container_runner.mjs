/**
 * Eval-only Phase 4 container runner (mounted read-only into throwaway container).
 * Calls meeting-bot's own AudioSink, Recorder, and fakeMediaArgs modules without
 * modifying any application code and without any auth files.
 */
import { createRequire } from 'module';
import { AudioSink } from '/app/src/recording/AudioSink.js';
import { Recorder } from '/app/src/recording/Recorder.js';
import { fakeMediaArgs } from '/app/src/core/BrowserManager.js';

const require = createRequire('/app/package.json');
const { chromium } = require('playwright');

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function runOneSession(spec) {
  const tStartMs = Date.now();
  const sink = await AudioSink.provision(spec.sessionId);
  const recorder = new Recorder(spec.sessionId, sink.monitorSource);
  let browser = null;
  let context = null;
  let stopOutcome = 'unknown';
  let ffmpegExitCode = null;
  let ffmpegExitSignal = null;
  let playbackStartedAt = null;
  let playbackEndedAt = null;
  let ffmpegStartedAt = null;
  let stopRequestedAt = null;
  let stopFinishedAt = null;
  let audioDurationMeta = null;

  try {
    const launchArgs = [
      ...fakeMediaArgs(),
      '--autoplay-policy=no-user-gesture-required',
      '--disable-blink-features=AutomationControlled',
      '--no-sandbox',
      '--disable-setuid-sandbox',
      '--disable-dev-shm-usage',
      '--disable-gpu',
    ];

    browser = await chromium.launch({
      headless: false,
      channel: 'chrome',
      env: sink.sinkName ? { ...process.env, PULSE_SINK: sink.sinkName } : undefined,
      args: launchArgs,
    });

    context = await browser.newContext();
    const page = await context.newPage();

    await page.goto(spec.url, { waitUntil: 'load', timeout: 30000 });
    await page.waitForFunction(() => window.__audioReady === true, null, { timeout: 30000 });
    audioDurationMeta = await page.evaluate(() => window.__audioDuration);

    // Start capture right before triggering playback
    ffmpegStartedAt = Date.now();
    const ffmpegProc = recorder.ffmpeg.start();
    const exitPromise = new Promise((resolve) => {
      ffmpegProc.once('close', (code, signal) => {
        ffmpegExitCode = code;
        ffmpegExitSignal = signal;
        resolve({ code, signal });
      });
    });

    // Brief yield to spawn ffmpeg cleanly before starting playback
    await sleep(20);

    playbackStartedAt = Date.now();
    await page.evaluate(() => window.startPlayback());

    if (spec.mode === 'full') {
      const waitTimeoutMs = Math.max(60000, Math.ceil((audioDurationMeta || 90) * 1000) + 60000);
      await page.waitForFunction(() => window.__playbackEnded === true, null, {
        polling: 200,
        timeout: waitTimeoutMs,
      });
      playbackEndedAt = Date.now();
      const postWaitMs = Math.round((spec.waitAfterEndSeconds ?? 2.0) * 1000);
      await sleep(postWaitMs);
      stopRequestedAt = Date.now();
      await recorder.stop();
      await exitPromise;
      stopFinishedAt = Date.now();
      stopOutcome = 'normal_q';
    } else if (spec.mode === 'stop_at_30') {
      const targetMs = Math.round((spec.cutSeconds ?? 30.0) * 1000);
      await sleep(targetMs);
      stopRequestedAt = Date.now();
      await recorder.stop();
      await exitPromise;
      stopFinishedAt = Date.now();
      stopOutcome = 'normal_stop_at_30s';
    } else if (spec.mode === 'sigkill_at_30') {
      const targetMs = Math.round((spec.cutSeconds ?? 30.0) * 1000);
      await sleep(targetMs);
      stopRequestedAt = Date.now();
      ffmpegProc.kill('SIGKILL');
      await exitPromise;
      stopFinishedAt = Date.now();
      stopOutcome = 'sigkill_at_30s';
    } else {
      throw new Error(`Unknown session mode: ${spec.mode}`);
    }
  } finally {
    if (context) {
      await context.close().catch(() => {});
    }
    if (browser) {
      await browser.close().catch(() => {});
    }
    await sink.release().catch(() => {});
  }

  return {
    sessionId: spec.sessionId,
    mode: spec.mode,
    sinkName: sink.sinkName,
    monitorSource: sink.monitorSource,
    outputPath: recorder.outputPath,
    audioDurationMeta,
    ffmpegStartedAtMs: ffmpegStartedAt,
    playbackStartedAtMs: playbackStartedAt,
    playbackEndedAtMs: playbackEndedAt,
    stopRequestedAtMs: stopRequestedAt,
    stopFinishedAtMs: stopFinishedAt,
    totalWallSeconds: (Date.now() - tStartMs) / 1000.0,
    stopOutcome,
    ffmpegExitCode,
    ffmpegExitSignal,
  };
}

async function main() {
  const raw = process.argv[2];
  if (!raw) {
    console.error('Usage: node /opt/eval/container_runner.mjs <json-spec>');
    process.exit(2);
  }
  const parsed = JSON.parse(raw);
  const sessions = parsed.sessions || [parsed];
  const results = await Promise.all(sessions.map((s) => runOneSession(s)));
  console.log(JSON.stringify({ status: 'OK', results }));
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
