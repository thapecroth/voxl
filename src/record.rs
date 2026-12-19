//! Screenshots and recordings over HTTP, for agents and scripts:
//!
//! - `GET /screenshot`: the screen as a PNG.
//! - `GET /record?seconds=N`: records N seconds, returns an MP4.
//! - `GET /record?seconds=N&quality=detail`: short, exclusive buffered playback.
//! - `POST /record/start` -> `{"id": n}`, then `POST /record/stop?id=n`: returns an MP4
//!   of everything in between.
//!
//! A recording is the H.264 stream voxl already encodes, rewrapped as MP4: the recorder
//! joins as one more viewer that acknowledges frames at once, so it costs almost no
//! CPU and never slows real viewers down. Like the stream, it holds frames only when
//! the screen changes, and it doesn't include the cursor (viewers draw it locally).

use crate::hub::{BufferedAbort, Client, Hub, Out};
use crate::mp4;
use axum::body::Body;
use axum::extract::{Query, State};
use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Response};
use bytes::Bytes;
use futures_util::stream;
use parking_lot::Mutex;
use std::collections::HashMap;
use std::convert::Infallible;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::{mpsc, oneshot, OwnedSemaphorePermit, Semaphore};

/// How long a started recording that ran into the length limit waits for its
/// `/record/stop` before it is discarded (the caller may have crashed or forgotten).
const UNCLAIMED: Duration = Duration::from_secs(60);
const BUFFERED_DURATION: Duration = Duration::from_secs(10);
// Remuxing holds both encoded samples and the resulting clip briefly. Bound the
// input, output and metadata, and keep only one of these operations in flight.
const BUFFERED_INPUT_LIMIT: usize = 15 * 1024 * 1024;
const BUFFERED_OUTPUT_LIMIT: usize = 16 * 1024 * 1024;
const BUFFERED_FRAME_LIMIT: usize = 1200;

pub struct Recorder {
    pub hub: Arc<Hub>,
    /// Longest recording; a started one stops on its own after this.
    pub max: Duration,
    active: Mutex<HashMap<u64, Active>>,
    next: AtomicU64,
    buffered_slot: Arc<Semaphore>,
}

struct Active {
    stop: oneshot::Sender<()>,
    done: tokio::task::JoinHandle<Result<Vec<u8>, String>>,
}

impl Recorder {
    pub fn new(hub: Arc<Hub>, max: Duration) -> Arc<Self> {
        Arc::new(Recorder {
            hub,
            max,
            active: Mutex::new(HashMap::new()),
            next: AtomicU64::new(1),
            buffered_slot: Arc::new(Semaphore::new(1)),
        })
    }
}

/// The screen as captured (BGRX, 4 bytes a pixel, rows packed), for a screenshot.
pub struct Snapshot {
    pub width: usize,
    pub height: usize,
    pub bgrx: Vec<u8>,
    /// The latest change (`/wait`) the pixels include.
    pub seq: u64,
}

impl Snapshot {
    /// RGB (8 bits per channel), exactly as on screen.
    fn to_rgb(&self) -> Vec<u8> {
        let mut out = vec![0u8; self.width * self.height * 3];
        for (o, p) in out.chunks_exact_mut(3).zip(self.bgrx.chunks_exact(4)) {
            o.copy_from_slice(&[p[2], p[1], p[0]]);
        }
        out
    }
}

fn err(code: StatusCode, msg: impl Into<String>) -> Response {
    (
        code,
        [(header::CONTENT_TYPE, "application/json")],
        serde_json::json!({ "error": msg.into() }).to_string(),
    )
        .into_response()
}

fn video(mp4: Vec<u8>) -> Response {
    (
        [
            (header::CONTENT_TYPE, "video/mp4"),
            (header::CONTENT_DISPOSITION, "inline; filename=\"voxl.mp4\""),
        ],
        mp4,
    )
        .into_response()
}

fn buffered_video(mp4: Vec<u8>, permit: OwnedSemaphorePermit) -> Response {
    let len = mp4.len();
    let chunks = stream::unfold(
        (Bytes::from(mp4), permit),
        |(mut data, permit)| async move {
            if data.is_empty() {
                return None;
            }
            let next = data.split_to(data.len().min(64 * 1024));
            Some((Ok::<_, Infallible>(next), (data, permit)))
        },
    );
    (
        [
            (header::CONTENT_TYPE, "video/mp4".to_owned()),
            (
                header::CONTENT_DISPOSITION,
                "inline; filename=\"voxl.mp4\"".to_owned(),
            ),
            (header::CACHE_CONTROL, "no-store".to_owned()),
            (header::CONTENT_LENGTH, len.to_string()),
        ],
        Body::from_stream(chunks),
    )
        .into_response()
}

pub async fn screenshot(State(r): State<Arc<Recorder>>) -> Response {
    let (tx, rx) = oneshot::channel();
    r.hub.snapshots.lock().push(tx);
    r.hub.wake();
    let Ok(Ok(frame)) = tokio::time::timeout(Duration::from_secs(5), rx).await else {
        return err(StatusCode::SERVICE_UNAVAILABLE, "no frame from capture");
    };
    let seq = frame.seq;
    let png = tokio::task::spawn_blocking(move || {
        let (w, h) = (frame.width as u32, frame.height as u32);
        let mut out = Vec::new();
        let mut enc = png::Encoder::new(&mut out, w, h);
        enc.set_color(png::ColorType::Rgb);
        enc.set_depth(png::BitDepth::Eight);
        enc.set_compression(png::Compression::Fast);
        enc.write_header()
            .and_then(|mut w| w.write_image_data(&frame.to_rgb()))
            .map(|_| out)
            .map_err(|e| e.to_string())
    })
    .await;
    match png {
        Ok(Ok(png)) => {
            let mut res = (
                [
                    (header::CONTENT_TYPE, "image/png"),
                    (header::CACHE_CONTROL, "no-store"),
                ],
                png,
            )
                .into_response();
            // For `/wait?change&since=`: changes after this screenshot.
            res.headers_mut()
                .insert("x-voxl-seq", header::HeaderValue::from(seq));
            res
        }
        Ok(Err(e)) => err(StatusCode::INTERNAL_SERVER_ERROR, e),
        Err(e) => err(StatusCode::INTERNAL_SERVER_ERROR, e.to_string()),
    }
}

/// Joins as a viewer and collects frames until `stop`, `max` or a geometry change.
#[allow(clippy::result_large_err)]
fn begin(
    r: &Arc<Recorder>,
    stop: oneshot::Receiver<()>,
    max: Duration,
) -> Result<tokio::task::JoinHandle<Result<Vec<u8>, String>>, Response> {
    if r.hub.stripes.lock().len() > 1 {
        return Err(err(
            StatusCode::CONFLICT,
            "recording needs a single-stripe stream (--stripes 1)",
        ));
    }
    let (tx, rx) = mpsc::unbounded_channel();
    let client = r.hub.add_recorder(tx);
    let hub = r.hub.clone();
    Ok(tokio::spawn(async move {
        let res = collect(&hub, &client, rx, stop, max).await;
        hub.remove_client(client.id);
        res
    }))
}

fn record_frame(
    hub: &Hub,
    client: &Client,
    frames: &mut Vec<mp4::Frame>,
    size: &mut (u32, u32),
    start: Instant,
    b: Bytes,
) {
    // Acknowledge at once, so a recording never holds the encoder back.
    client.on_ack(u32::from_be_bytes([b[2], b[3], b[4], b[5]]));
    hub.wake();
    if frames.is_empty() {
        *size = (
            hub.width.load(Ordering::Relaxed),
            hub.height.load(Ordering::Relaxed),
        );
    }
    // Time the frame was captured: now, less the pipeline time in its header.
    let pipe = u32::from_be_bytes([b[6], b[7], b[8], b[9]]) as u64 / 10;
    let ms = (start.elapsed().as_millis() as u64).saturating_sub(pipe);
    let ms = frames.last().map_or(ms, |l| ms.max(l.ms + 1));
    frames.push(mp4::Frame {
        ms,
        key: b[1] & 1 == 1,
        data: b.slice(16..),
    });
}

async fn collect(
    hub: &Hub,
    client: &Client,
    mut rx: mpsc::UnboundedReceiver<Out>,
    mut stop: oneshot::Receiver<()>,
    max: Duration,
) -> Result<Vec<u8>, String> {
    let start = Instant::now();
    let deadline = tokio::time::sleep(max);
    tokio::pin!(deadline);
    let mut frames: Vec<mp4::Frame> = Vec::new();
    let mut size = (0, 0);
    loop {
        tokio::select! {
            _ = &mut stop => break,
            _ = &mut deadline => break,
            m = rx.recv() => match m {
                None => break,
                Some(Out::Bin(b)) if b.len() > 16 && b[0] == 0x01 => {
                    record_frame(hub, client, &mut frames, &mut size, start, b);
                }
                // A capture restart or closed subscription ends this recording.
                Some(Out::Text(t)) if !frames.is_empty()
                    && (t.contains("\"hello\"") || t.contains("\"close\"")) => break,
                _ => {}
            },
        }
    }
    let end = start.elapsed().as_millis() as u64;
    tokio::task::spawn_blocking(move || mp4::write(&frames, size.0, size.1, end))
        .await
        .map_err(|e| e.to_string())?
}

/// Attach the detail subscription to the HTTP future, so a cancelled fetch
/// releases capture immediately without leaving a detached recorder behind.
struct BufferedCapture {
    hub: Arc<Hub>,
    client: Arc<Client>,
    active: bool,
}

impl Drop for BufferedCapture {
    fn drop(&mut self) {
        if self.active {
            self.hub.remove_client(self.client.id);
        }
    }
}

async fn record_buffered(r: Arc<Recorder>, len: Duration) -> Response {
    if r.hub.stripes.lock().len() != 1 {
        return err(
            StatusCode::CONFLICT,
            "buffered playback needs a single-stripe stream (--stripes 1)",
        );
    }
    let Ok(permit) = r.buffered_slot.clone().try_acquire_owned() else {
        return err(
            StatusCode::CONFLICT,
            "buffered playback is already in progress",
        );
    };
    let (tx, mut rx) = mpsc::unbounded_channel();
    let Some((client, mut abort)) = r.hub.add_buffered_recorder(tx, BUFFERED_INPUT_LIMIT) else {
        return err(
            StatusCode::CONFLICT,
            "pause live video and stop other recordings before preparing buffered playback",
        );
    };
    let mut capture = BufferedCapture {
        hub: r.hub.clone(),
        client,
        active: true,
    };
    let start = Instant::now();
    let deadline = tokio::time::sleep(len);
    tokio::pin!(deadline);
    let mut frames = Vec::new();
    let mut size = (0, 0);
    loop {
        tokio::select! {
            biased;
            _ = abort.changed() => break,
            _ = &mut deadline => break,
            msg = rx.recv() => match msg {
                Some(Out::Bin(b)) if b.len() > 16 && b[0] == 0x01 => {
                    if frames.len() >= BUFFERED_FRAME_LIMIT {
                        return err(StatusCode::PAYLOAD_TOO_LARGE, "buffered playback exceeded its frame limit");
                    }
                    record_frame(&capture.hub, &capture.client, &mut frames, &mut size, start, b);
                }
                None => break,
                _ => {}
            },
        }
    }
    let abort = capture.hub.finish_buffered_recording(&capture.client);
    capture.active = false;
    match abort {
        Some(BufferedAbort::VideoStarted) => {
            return err(
                StatusCode::CONFLICT,
                "video started while preparing buffered playback",
            )
        }
        Some(BufferedAbort::DisplayChanged) => {
            return err(
                StatusCode::CONFLICT,
                "display changed while preparing buffered playback",
            )
        }
        Some(BufferedAbort::ByteLimit) => {
            return err(
                StatusCode::PAYLOAD_TOO_LARGE,
                "buffered playback exceeded its byte limit",
            )
        }
        None => {}
    }
    // The queue may still hold samples captured just before the deadline. Drop
    // those before allocating the output MP4 and hold the permit through muxing
    // even if the HTTP caller disconnects in the meantime.
    drop(rx);
    let end = start.elapsed().as_millis() as u64;
    match tokio::task::spawn_blocking(move || (mp4::write(&frames, size.0, size.1, end), permit))
        .await
    {
        Ok((Ok(mp4), permit)) if mp4.len() <= BUFFERED_OUTPUT_LIMIT => buffered_video(mp4, permit),
        Ok((Ok(_), _)) => err(
            StatusCode::PAYLOAD_TOO_LARGE,
            "buffered playback exceeded its byte limit",
        ),
        Ok((Err(e), _)) => err(StatusCode::INTERNAL_SERVER_ERROR, e),
        Err(e) => err(StatusCode::INTERNAL_SERVER_ERROR, e.to_string()),
    }
}

/// How long `GET /record?seconds=` records: `secs`, at most `max`. None unless positive.
fn record_len(secs: f64, max: Duration) -> Option<Duration> {
    if secs.is_nan() || secs <= 0.0 {
        return None;
    }
    // Cap before converting: from_secs_f64 panics on infinite or huge values, and
    // with panic = "abort" that would take the whole server down.
    Some(Duration::from_secs_f64(secs.min(max.as_secs_f64())))
}

pub async fn record(
    State(r): State<Arc<Recorder>>,
    Query(q): Query<HashMap<String, String>>,
) -> Response {
    let secs: f64 = q.get("seconds").and_then(|s| s.parse().ok()).unwrap_or(5.0);
    let buffered = q.get("quality").is_some_and(|quality| quality == "detail");
    let max = if buffered {
        r.max.min(BUFFERED_DURATION)
    } else {
        r.max
    };
    let Some(len) = record_len(secs, max) else {
        return err(StatusCode::BAD_REQUEST, "seconds must be positive");
    };
    if buffered {
        return record_buffered(r, len).await;
    }
    // The deadline ends it; the stop side is never used.
    let (_keep, stop) = oneshot::channel();
    let done = match begin(&r, stop, len) {
        Ok(d) => d,
        Err(e) => return e,
    };
    match done.await {
        Ok(Ok(mp4)) => video(mp4),
        Ok(Err(e)) => err(StatusCode::INTERNAL_SERVER_ERROR, e),
        Err(e) => err(StatusCode::INTERNAL_SERVER_ERROR, e.to_string()),
    }
}

pub async fn start(State(r): State<Arc<Recorder>>) -> Response {
    let (stop_tx, stop) = oneshot::channel();
    let done = match begin(&r, stop, r.max) {
        Ok(d) => d,
        Err(e) => return e,
    };
    let id = r.next.fetch_add(1, Ordering::Relaxed);
    r.active.lock().insert(
        id,
        Active {
            stop: stop_tx,
            done,
        },
    );
    log::info!("recording {id} started");
    // Nobody may ever stop it: once it has ended on its own, drop it after a grace period
    // instead of holding the clip in memory forever.
    let rec = r.clone();
    tokio::spawn(async move {
        tokio::time::sleep(rec.max + UNCLAIMED).await;
        if rec.active.lock().remove(&id).is_some() {
            log::info!("recording {id} was never stopped; discarded");
        }
    });
    (
        [(header::CONTENT_TYPE, "application/json")],
        serde_json::json!({ "id": id, "max_seconds": r.max.as_secs() }).to_string(),
    )
        .into_response()
}

pub async fn stop(
    State(r): State<Arc<Recorder>>,
    Query(q): Query<HashMap<String, String>>,
) -> Response {
    let id = q.get("id").and_then(|s| s.parse::<u64>().ok());
    let Some(a) = id.and_then(|id| r.active.lock().remove(&id)) else {
        return err(StatusCode::NOT_FOUND, "no such recording");
    };
    let _ = a.stop.send(());
    log::info!("recording {} stopped", id.unwrap_or(0));
    match a.done.await {
        Ok(Ok(mp4)) => video(mp4),
        Ok(Err(e)) => err(StatusCode::INTERNAL_SERVER_ERROR, e),
        Err(e) => err(StatusCode::INTERNAL_SERVER_ERROR, e.to_string()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn buffered_recorder(hub: &Arc<Hub>) -> Arc<Recorder> {
        *hub.stripes.lock() = vec![(0, 32)];
        Recorder::new(hub.clone(), BUFFERED_DURATION)
    }

    async fn wait_for_buffered_capture(hub: &Arc<Hub>) {
        tokio::time::timeout(Duration::from_secs(2), async {
            while !hub.video_clients().iter().any(|c| c.is_buffered()) {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("buffered capture joined");
    }

    #[test]
    fn record_len_is_positive_and_capped() {
        let max = Duration::from_secs(300);
        assert_eq!(record_len(2.5, max), Some(Duration::from_millis(2500)));
        assert_eq!(record_len(1e100, max), Some(max));
        assert_eq!(record_len(f64::INFINITY, max), Some(max));
        assert_eq!(record_len(0.0, max), None);
        assert_eq!(record_len(-1.0, max), None);
        assert_eq!(record_len(f64::NAN, max), None);
    }

    #[tokio::test]
    async fn resuming_live_aborts_buffered_capture_but_keeps_live_viewer() {
        let hub = Hub::new();
        let recorder = buffered_recorder(&hub);
        let (tx, mut rx) = mpsc::unbounded_channel();
        let viewer = hub.add_client(tx);
        hub.set_video(&viewer, false);
        assert!(
            matches!(rx.try_recv(), Ok(Out::Text(s)) if s == r#"{"t":"video-state","on":false}"#)
        );
        let capture = tokio::spawn(record_buffered(recorder.clone(), BUFFERED_DURATION));
        wait_for_buffered_capture(&hub).await;
        assert_eq!(
            record_buffered(recorder.clone(), BUFFERED_DURATION)
                .await
                .status(),
            StatusCode::CONFLICT
        );
        hub.set_video(&viewer, true);
        assert!(
            matches!(rx.try_recv(), Ok(Out::Text(s)) if s == r#"{"t":"video-state","on":true}"#)
        );
        assert_eq!(capture.await.unwrap().status(), StatusCode::CONFLICT);
        assert_eq!(
            hub.video_clients().iter().map(|c| c.id).collect::<Vec<_>>(),
            [viewer.id]
        );
        assert!(viewer.needs_keyframe.load(Ordering::Relaxed));
        assert_eq!(recorder.buffered_slot.available_permits(), 1);
        assert_eq!(
            record_buffered(recorder, BUFFERED_DURATION).await.status(),
            StatusCode::CONFLICT
        );
    }

    #[tokio::test]
    async fn dropping_buffered_request_releases_capture_and_permit() {
        let hub = Hub::new();
        let recorder = buffered_recorder(&hub);
        let capture = tokio::spawn(record_buffered(recorder.clone(), BUFFERED_DURATION));
        wait_for_buffered_capture(&hub).await;
        capture.abort();
        assert!(capture.await.unwrap_err().is_cancelled());
        assert!(hub.video_clients().is_empty());
        assert_eq!(recorder.buffered_slot.available_permits(), 1);
    }

    #[test]
    fn buffered_budget_covers_samples_before_they_enter_the_queue() {
        let hub = Hub::new();
        *hub.stripes.lock() = vec![(0, 32)];
        let (tx, _rx) = mpsc::unbounded_channel();
        let (client, _) = hub.add_buffered_recorder(tx, 32).unwrap();
        assert!(client.reserve_video_bytes(16));
        assert!(client.reserve_video_bytes(16));
        assert!(!client.reserve_video_bytes(1));
        assert!(hub.video_clients().is_empty());
        assert_eq!(
            hub.finish_buffered_recording(&client),
            Some(BufferedAbort::ByteLimit)
        );
    }

    #[test]
    fn buffered_download_holds_the_slot_until_response_drops() {
        let semaphore = Arc::new(Semaphore::new(1));
        let permit = semaphore.clone().try_acquire_owned().unwrap();
        let response = buffered_video(vec![0; 64], permit);
        assert_eq!(response.headers()[header::CONTENT_LENGTH], "64");
        assert_eq!(semaphore.available_permits(), 0);
        drop(response);
        assert_eq!(semaphore.available_permits(), 1);
    }
}
