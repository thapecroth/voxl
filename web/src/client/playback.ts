// Choose live encoder preferences and download a bounded clip before playing it.
import { cmd } from '../protocol';
import type { Quality } from '../protocol';
import { el } from './app';
import type { App } from './app';

const MAX_CLIP_BYTES = 16 * 1024 * 1024;
const CAPTURE_SECONDS = 10;

async function downloadClip(signal: AbortSignal, update: (s: string) => void) {
	const url = new URL('record', location.href);
	const token = new URLSearchParams(location.search).get('token');
	if (token !== null) url.searchParams.set('token', token);
	url.searchParams.set('seconds', String(CAPTURE_SECONDS));
	url.searchParams.set('quality', 'detail');
	const response = await fetch(url, {
		signal,
		cache: 'no-store',
		redirect: 'error',
	});
	const contentType = response.headers.get('content-type');
	if (!response.ok) {
		const body = contentType?.startsWith('application/json')
			? await response.json().catch(() => null)
			: null;
		throw new Error(
			typeof body?.error === 'string'
				? body.error.slice(0, 180)
				: `Couldn’t capture the clip (${response.status}).`
		);
	}
	if (!response.body || !contentType?.startsWith('video/mp4'))
		throw new Error('The server didn’t return a video clip.');

	const length = Number(response.headers.get('content-length'));
	const tooLarge = 'This clip exceeds the 16 MiB buffer limit.';
	if (length > MAX_CLIP_BYTES) throw new Error(tooLarge);
	const reader = response.body.getReader();
	const chunks: Uint8Array[] = [];
	let size = 0;
	let progress = 0;
	update('Buffering clip…');
	try {
		for (;;) {
			// oxlint-disable-next-line no-await-in-loop
			const { done, value } = await reader.read();
			if (done) break;
			size += value.byteLength;
			if (size > MAX_CLIP_BYTES) throw new Error(tooLarge);
			chunks.push(value);
			const percent = length
				? Math.min(100, Math.floor((size * 10) / length) * 10)
				: 0;
			if (percent > progress) {
				progress = percent;
				update(`Buffering clip… ${progress}%`);
			}
		}
	} finally {
		void reader.cancel().catch(() => {});
		reader.releaseLock();
	}
	if (!size) throw new Error('The clip is empty. Try buffering again.');
	return new Blob(chunks, { type: 'video/mp4' });
}

type Phase = 'live' | 'pausing' | 'buffering' | 'playback' | 'resuming';

export function createPlayback(
	app: App,
	setInputPaused: (on: boolean) => void
) {
	const picker = el('quality-picker');
	const button = el<HTMLButtonElement>('quality-btn');
	const panel = el('quality-menu');
	const quality = el<HTMLSelectElement>('live-quality');
	const buffer = el<HTMLButtonElement>('buffer-clip');
	const bufferHint = el('buffer-clip-hint');
	const clip = el<HTMLVideoElement>('buffered-clip');
	const bar = el('playback-bar');
	const status = el('playback-status');
	const goLive = el<HTMLButtonElement>('go-live');
	let phase: Phase = 'live';
	let request: AbortController | null = null;
	let objectUrl: string | null = null;
	let pauseTimer: ReturnType<typeof setTimeout> | undefined;
	let failure = '';

	function showPanel(open: boolean) {
		panel.hidden = !open;
		button.setAttribute('aria-expanded', String(open));
		app.tools.classList.toggle('quality-open', open);
		if (open) quality.focus({ preventScroll: true });
	}

	function setup(supported: boolean, canBuffer = false) {
		picker.hidden = !supported;
		buffer.disabled = !canBuffer;
		bufferHint.textContent = canBuffer
			? 'Download up to 10 seconds of silent, high-detail video before playback.'
			: 'Buffered clips require a single-stripe video stream.';
		if (supported) app.send(cmd.quality(quality.value as Quality));
		else showPanel(false);
	}

	button.addEventListener('click', () => showPanel(panel.hidden));
	picker.addEventListener('keydown', (e) => {
		if (e.key === 'Escape' && !panel.hidden) {
			e.preventDefault();
			e.stopPropagation();
			showPanel(false);
			button.focus({ preventScroll: true });
		}
	});
	picker.addEventListener('focusout', (e) => {
		if (!picker.contains(e.relatedTarget as Node | null)) showPanel(false);
	});
	document.addEventListener(
		'pointerdown',
		(e) => {
			if (!picker.contains(e.target as Node)) showPanel(false);
		},
		true
	);
	quality.addEventListener('change', () =>
		app.send(cmd.quality(quality.value as Quality))
	);

	function cleanup() {
		clearTimeout(pauseTimer);
		request?.abort();
		request = null;
		if (objectUrl) {
			clip.pause();
			clip.removeAttribute('src');
			clip.load();
			URL.revokeObjectURL(objectUrl);
			objectUrl = null;
		}
		clip.hidden = true;
	}

	function resume(error = '') {
		if (phase === 'live' || phase === 'resuming') return;
		phase = 'resuming';
		failure = error;
		cleanup();
		status.textContent = 'Returning to live…';
		goLive.setAttribute('aria-disabled', 'true');
		app.post({ t: 'clip-pause', on: false });
	}

	function liveFrame() {
		if (phase !== 'resuming') return;
		phase = 'live';
		setInputPaused(false);
		if (failure) {
			status.textContent = failure;
			goLive.textContent = 'Dismiss';
			goLive.removeAttribute('aria-disabled');
		} else {
			if (
				document.activeElement === goLive &&
				!app.tools.classList.contains('touch')
			)
				app.kbd.focus({ preventScroll: true });
			bar.hidden = true;
		}
	}

	function begin() {
		if (phase !== 'live' || picker.hidden || buffer.disabled) return;
		phase = 'pausing';
		failure = '';
		request = new AbortController();
		showPanel(false);
		setInputPaused(true);
		bar.hidden = false;
		status.textContent = 'Pausing live video…';
		goLive.removeAttribute('aria-disabled');
		goLive.textContent = 'Go Live';
		goLive.focus({ preventScroll: true });
		pauseTimer = setTimeout(
			() => resume('Couldn’t pause live video. Try buffering again.'),
			5000
		);
		app.post({ t: 'clip-pause', on: true });
	}

	async function paused() {
		if (phase !== 'pausing' || !request) return;
		clearTimeout(pauseTimer);
		phase = 'buffering';
		const controller = request;
		const { signal } = controller;
		status.textContent = 'Capturing clip…';
		try {
			const blob = await downloadClip(signal, (message) => {
				if (!signal.aborted) status.textContent = message;
			});
			if (signal.aborted) return;
			objectUrl = URL.createObjectURL(blob);
			clip.src = objectUrl;
			clip.muted = true;
			clip.hidden = false;
			phase = 'playback';
			status.textContent = 'Buffered playback';
			clip.play().catch(() => {});
		} catch (error) {
			if (!signal.aborted) {
				const message =
					error instanceof Error && !(error instanceof TypeError)
						? error.message
						: 'Couldn’t download the clip. Try buffering again.';
				resume(message);
			}
		} finally {
			if (request === controller) {
				controller.abort();
				request = null;
			}
		}
	}

	function disconnect() {
		setup(false);
		if (phase === 'live') return;
		cleanup();
		phase = 'resuming';
		status.textContent = 'Reconnecting to live…';
		goLive.setAttribute('aria-disabled', 'true');
		app.post({ t: 'clip-pause', on: false });
	}

	buffer.addEventListener('click', begin);
	goLive.addEventListener('click', () => {
		if (phase !== 'live') resume();
		else {
			failure = '';
			bar.hidden = true;
			button.focus({ preventScroll: true });
		}
	});
	clip.addEventListener('play', () => {
		if (phase === 'playback') status.textContent = 'Buffered playback';
	});
	clip.addEventListener('ended', () => {
		if (phase === 'playback') status.textContent = 'Clip ended';
	});
	clip.addEventListener('error', () => {
		if (phase === 'playback')
			resume('Couldn’t play the clip. Try buffering again.');
	});
	return { setup, paused, liveFrame, disconnect };
}
