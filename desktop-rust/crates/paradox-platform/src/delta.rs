//! Skydive-inspired tile-delta tracker and perceptual dHash matching
//! `paradox/vision/frame_delta.py`.

use std::time::{Duration, Instant};

use image::codecs::jpeg::JpegEncoder;
use image::imageops::{crop_imm, resize, FilterType};
use image::{ExtendedColorType, GrayImage, RgbImage};
use serde::{Deserialize, Serialize};

use crate::{PlatformError, UiElementInfo};

const DEFAULT_GRID_SIZE: usize = 16;
const DEFAULT_TILE_SAMPLES: usize = 8;
const DEFAULT_PIXEL_DIFF_THRESHOLD: f32 = 10.0;
const DEFAULT_TILE_CHANGE_THRESHOLD: f32 = 0.015;
const DEFAULT_MIN_FRAME_CHANGE_RATIO: f32 = 0.025;
const DEFAULT_DHASH_SKIP_DISTANCE: u32 = 1;
const DEFAULT_ROI_PADDING_PX: u32 = 24;
const DEFAULT_KEYFRAME_INTERVAL_SECS: u64 = 30;
const DEFAULT_JPEG_QUALITY: u8 = 55;
const MAX_ROI_AREA_FRAC: f64 = 0.65;

/// Output of ingesting a frame into [`TileDeltaTracker`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DeltaResult {
    pub changed: bool,
    pub skipped: bool,
    pub full_frame: bool,
    pub dhash: String,
    pub change_ratio: f64,
    pub roi_box: Option<[u32; 4]>,
    pub jpeg_bytes: Vec<u8>,
    pub width: u32,
    pub height: u32,
    pub frames_seen: u64,
    pub frames_skipped: u64,
}

/// Aggregated delta stream statistics.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DeltaStats {
    pub frames_seen: u64,
    pub frames_skipped: u64,
    pub frames_roi: u64,
    pub skip_rate: f64,
    pub bytes_seen: u64,
    pub bytes_emitted: u64,
    pub bytes_saved: u64,
    pub byte_savings_rate: f64,
}

/// Convert packed RGB bytes to ITU-R 601-2 grayscale matching Pillow's `convert("L")`.
fn rgb_to_gray_image(width: u32, height: u32, rgb: &[u8]) -> Result<GrayImage, PlatformError> {
    let expected = (width as usize)
        .checked_mul(height as usize)
        .and_then(|px| px.checked_mul(3))
        .ok_or_else(|| PlatformError::InvalidArg("frame dimensions overflow".into()))?;
    if width == 0 || height == 0 {
        return Err(PlatformError::InvalidArg(
            "frame width and height must be positive".into(),
        ));
    }
    if rgb.len() < expected {
        return Err(PlatformError::InvalidArg(format!(
            "rgb buffer too small: got {} bytes, need {expected}",
            rgb.len()
        )));
    }
    let mut gray = Vec::with_capacity((width * height) as usize);
    for px in rgb[..expected].chunks_exact(3) {
        let luma = (px[0] as u32 * 299 + px[1] as u32 * 587 + px[2] as u32 * 114 + 500) / 1000;
        gray.push(luma as u8);
    }
    GrayImage::from_raw(width, height, gray)
        .ok_or_else(|| PlatformError::Image("failed to construct grayscale image".into()))
}

/// Compute an 8x8 horizontal-gradient perceptual difference hash (16-char lowercase hex),
/// matching `paradox/vision/frame_delta.py::compute_dhash`.
pub fn compute_dhash_rgb(width: u32, height: u32, rgb: &[u8]) -> String {
    let Ok(gray) = rgb_to_gray_image(width, height, rgb) else {
        return "0000000000000000".to_string();
    };
    compute_dhash_gray(&gray)
}

fn compute_dhash_gray(gray: &GrayImage) -> String {
    let small = resize(gray, 9, 8, FilterType::Triangle);
    let mut val: u64 = 0;
    for y in 0..8 {
        for x in 0..8 {
            let left = small.get_pixel(x, y)[0];
            let right = small.get_pixel(x + 1, y)[0];
            val = (val << 1) | u64::from(right > left);
        }
    }
    format!("{val:016x}")
}

/// Return Hamming bit distance between two equal-length hex hashes.
/// Returns `64` on empty, mismatched-length, or invalid hex inputs (matching Python).
pub fn hamming_distance(a: &str, b: &str) -> u32 {
    if a.is_empty() || b.is_empty() || a.len() != b.len() {
        return 64;
    }
    let Ok(va) = u128::from_str_radix(a, 16) else {
        return 64;
    };
    let Ok(vb) = u128::from_str_radix(b, 16) else {
        return 64;
    };
    (va ^ vb).count_ones()
}

/// Encode an RGB buffer to JPEG bytes at the requested quality (`1..=100`).
pub fn encode_jpeg_rgb(
    width: u32,
    height: u32,
    rgb: &[u8],
    quality: u8,
) -> Result<Vec<u8>, PlatformError> {
    let expected = (width as usize)
        .checked_mul(height as usize)
        .and_then(|px| px.checked_mul(3))
        .ok_or_else(|| PlatformError::InvalidArg("frame dimensions overflow".into()))?;
    if width == 0 || height == 0 {
        return Err(PlatformError::InvalidArg(
            "frame width and height must be positive".into(),
        ));
    }
    if rgb.len() < expected {
        return Err(PlatformError::InvalidArg(format!(
            "rgb buffer too small: got {} bytes, need {expected}",
            rgb.len()
        )));
    }
    let mut out = Vec::new();
    let mut encoder = JpegEncoder::new_with_quality(&mut out, quality.clamp(1, 100));
    encoder
        .encode(&rgb[..expected], width, height, ExtendedColorType::Rgb8)
        .map_err(|err| PlatformError::Image(err.to_string()))?;
    Ok(out)
}

/// Crisp 3x5 bitmap glyphs for digits 0..=9 used to draw Set-of-Mark `[N]` badges with zero extra deps.
const DIGIT_3X5: [[u8; 5]; 10] = [
    [0b111, 0b101, 0b101, 0b101, 0b111], // 0
    [0b010, 0b110, 0b010, 0b010, 0b111], // 1
    [0b111, 0b001, 0b111, 0b100, 0b111], // 2
    [0b111, 0b001, 0b111, 0b001, 0b111], // 3
    [0b101, 0b101, 0b111, 0b001, 0b001], // 4
    [0b111, 0b100, 0b111, 0b001, 0b111], // 5
    [0b111, 0b100, 0b111, 0b101, 0b111], // 6
    [0b111, 0b001, 0b001, 0b010, 0b010], // 7
    [0b111, 0b101, 0b111, 0b101, 0b111], // 8
    [0b111, 0b101, 0b111, 0b001, 0b111], // 9
];

const SOM_PALETTE: [[u8; 3]; 6] = [
    [255, 69, 58],   // red
    [0, 199, 190],   // teal
    [255, 159, 10],  // orange
    [48, 209, 88],   // green
    [94, 92, 230],   // indigo
    [255, 55, 95],   // pink
];

fn set_px(img: &mut RgbImage, x: i32, y: i32, color: [u8; 3]) {
    if x >= 0 && y >= 0 && (x as u32) < img.width() && (y as u32) < img.height() {
        img.put_pixel(x as u32, y as u32, image::Rgb(color));
    }
}

fn draw_rect_outline(img: &mut RgbImage, x0: i32, y0: i32, x1: i32, y1: i32, color: [u8; 3]) {
    for x in x0..=x1 {
        set_px(img, x, y0, color);
        set_px(img, x, y0 + 1, color);
        set_px(img, x, y1, color);
        set_px(img, x, y1 - 1, color);
    }
    for y in y0..=y1 {
        set_px(img, x0, y, color);
        set_px(img, x0 + 1, y, color);
        set_px(img, x1, y, color);
        set_px(img, x1 - 1, y, color);
    }
}

fn draw_som_badge(img: &mut RgbImage, x: i32, y: i32, id: usize, bg: [u8; 3]) {
    let digits: Vec<usize> = id
        .to_string()
        .bytes()
        .filter_map(|b| b.checked_sub(b'0').map(|d| d as usize))
        .collect();
    if digits.is_empty() {
        return;
    }
    let scale = 2_i32;
    let glyph_w = 3 * scale;
    let glyph_h = 5 * scale;
    let gap = scale;
    let pad = 2_i32;
    let bw = (digits.len() as i32) * glyph_w + ((digits.len() as i32 - 1) * gap) + pad * 2;
    let bh = glyph_h + pad * 2;

    let bx = x.clamp(0, (img.width() as i32 - bw).max(0));
    let by = y.clamp(0, (img.height() as i32 - bh).max(0));

    for py in by..(by + bh) {
        for px in bx..(bx + bw) {
            set_px(img, px, py, bg);
        }
    }
    let mut cx = bx + pad;
    let cy = by + pad;
    for d in digits {
        let rows = DIGIT_3X5[d.min(9)];
        for (ry, mask) in rows.iter().enumerate() {
            for rx in 0..3 {
                if (mask & (1 << (2 - rx))) != 0 {
                    for sy in 0..scale {
                        for sx in 0..scale {
                            set_px(img, cx + rx * scale + sx, cy + (ry as i32) * scale + sy, [255, 255, 255]);
                        }
                    }
                }
            }
        }
        cx += glyph_w + gap;
    }
}

/// Post-action pixel change summary distinguishing true local click effects from distant blinks.
#[derive(Debug, Clone, PartialEq)]
pub struct ActionDiffReport {
    pub global_changed_ratio: f64,
    pub local_roi_ratio: Option<f64>,
    pub changed_bbox_norm: Option<[i32; 4]>,
}

fn px_differs(a: &[u8], b: &[u8], idx: usize) -> bool {
    let dr = (a[idx] as i32 - b[idx] as i32).abs();
    let dg = (a[idx + 1] as i32 - b[idx + 1] as i32).abs();
    let db = (a[idx + 2] as i32 - b[idx + 2] as i32).abs();
    dr + dg + db > 45
}

/// Compare two RGB frames globally and inside the `click_norm ± roi_radius_norm` region.
/// Prevents false-positive `changed=true` signals caused by clock ticks or blinking carets.
pub fn compute_action_diff_rgb(
    width: u32,
    height: u32,
    before_rgb: &[u8],
    after_rgb: &[u8],
    click_norm: Option<(i64, i64)>,
    roi_radius_norm: i64,
) -> ActionDiffReport {
    let expected = (width as usize)
        .saturating_mul(height as usize)
        .saturating_mul(3);
    if width == 0
        || height == 0
        || before_rgb.len() < expected
        || after_rgb.len() < expected
        || expected == 0
    {
        return ActionDiffReport {
            global_changed_ratio: 1.0,
            local_roi_ratio: click_norm.map(|_| 1.0),
            changed_bbox_norm: None,
        };
    }

    let w = width as usize;
    let h = height as usize;
    let stride_x = (w / 100).max(1);
    let stride_y = (h / 100).max(1);
    let mut g_total = 0usize;
    let mut g_changed = 0usize;
    let mut min_x = w;
    let mut min_y = h;
    let mut max_x = 0usize;
    let mut max_y = 0usize;

    let mut y = 0usize;
    while y < h {
        let mut x = 0usize;
        while x < w {
            let idx = (y * w + x) * 3;
            g_total += 1;
            if px_differs(before_rgb, after_rgb, idx) {
                g_changed += 1;
                if x < min_x {
                    min_x = x;
                }
                if y < min_y {
                    min_y = y;
                }
                if x > max_x {
                    max_x = x;
                }
                if y > max_y {
                    max_y = y;
                }
            }
            x += stride_x;
        }
        y += stride_y;
    }

    let global_changed_ratio = if g_total == 0 {
        0.0
    } else {
        g_changed as f64 / g_total as f64
    };
    let changed_bbox_norm = if g_changed >= 2 {
        Some([
            ((min_x as f64 / w as f64) * 1000.0).round() as i32,
            ((min_y as f64 / h as f64) * 1000.0).round() as i32,
            ((max_x as f64 / w as f64) * 1000.0).round() as i32,
            ((max_y as f64 / h as f64) * 1000.0).round() as i32,
        ])
    } else {
        None
    };

    let local_roi_ratio = click_norm.map(|(cx, cy)| {
        let r = roi_radius_norm.clamp(15, 250);
        let x0 = (((cx - r).clamp(0, 1000) as f64 / 1000.0) * w as f64).floor() as usize;
        let x1 = (((cx + r).clamp(0, 1000) as f64 / 1000.0) * w as f64)
            .ceil()
            .min(w as f64) as usize;
        let y0 = (((cy - r).clamp(0, 1000) as f64 / 1000.0) * h as f64).floor() as usize;
        let y1 = (((cy + r).clamp(0, 1000) as f64 / 1000.0) * h as f64)
            .ceil()
            .min(h as f64) as usize;
        let rw = x1.saturating_sub(x0);
        let rh = y1.saturating_sub(y0);
        let rx_step = (rw / 64).max(1);
        let ry_step = (rh / 64).max(1);
        let mut l_total = 0usize;
        let mut l_changed = 0usize;
        let mut ly = y0;
        while ly < y1 {
            let mut lx = x0;
            while lx < x1 {
                let idx = (ly * w + lx) * 3;
                l_total += 1;
                if px_differs(before_rgb, after_rgb, idx) {
                    l_changed += 1;
                }
                lx += rx_step;
            }
            ly += ry_step;
        }
        if l_total == 0 {
            0.0
        } else {
            l_changed as f64 / l_total as f64
        }
    });

    ActionDiffReport {
        global_changed_ratio,
        local_roi_ratio,
        changed_bbox_norm,
    }
}

/// Downscale a raw RGB frame to fit within `max_w x max_h` (preserving aspect ratio),
/// optionally draw Set-of-Mark `[1]..[N]` bounding boxes + corner ID badges, and JPEG-encode.
/// Returns `(jpeg_bytes, out_width, out_height)`.
pub fn prepare_vlm_frame_rgb(
    width: u32,
    height: u32,
    rgb: &[u8],
    elems: &[UiElementInfo],
    max_w: u32,
    max_h: u32,
    quality: u8,
) -> Result<(Vec<u8>, u32, u32), PlatformError> {
    prepare_vlm_frame_with_diff_rgb(width, height, rgb, elems, None, max_w, max_h, quality)
}

/// Same as [`prepare_vlm_frame_rgb`], plus an optional bright-cyan change-highlight box
/// showing the exact region that changed after the previous action.
#[allow(clippy::too_many_arguments)]
pub fn prepare_vlm_frame_with_diff_rgb(
    width: u32,
    height: u32,
    rgb: &[u8],
    elems: &[UiElementInfo],
    diff_box_norm: Option<[i32; 4]>,
    max_w: u32,
    max_h: u32,
    quality: u8,
) -> Result<(Vec<u8>, u32, u32), PlatformError> {
    let expected = (width as usize)
        .checked_mul(height as usize)
        .and_then(|px| px.checked_mul(3))
        .ok_or_else(|| PlatformError::InvalidArg("frame dimensions overflow".into()))?;
    if width == 0 || height == 0 || rgb.len() < expected {
        return Err(PlatformError::InvalidArg("invalid raw RGB buffer".into()));
    }
    let src = RgbImage::from_raw(width, height, rgb[..expected].to_vec())
        .ok_or_else(|| PlatformError::Image("failed to build RGB image".into()))?;

    let scale = (max_w.max(1) as f64 / width as f64)
        .min(max_h.max(1) as f64 / height as f64)
        .min(1.0);
    let out_w = ((width as f64 * scale).round() as u32).max(1);
    let out_h = ((height as f64 * scale).round() as u32).max(1);

    let mut img = if out_w != width || out_h != height {
        resize(&src, out_w, out_h, FilterType::Triangle)
    } else {
        src
    };

    for (idx, el) in elems.iter().take(60).enumerate() {
        let [nx0, ny0, nx1, ny1] = el.norm_rect;
        if nx1 <= nx0 || ny1 <= ny0 {
            continue;
        }
        // Skip full-screen container boxes that clutter the frame.
        if (nx1 - nx0) > 850 && (ny1 - ny0) > 850 {
            continue;
        }
        let x0 = ((nx0.clamp(0, 1000) as i64 * out_w as i64) / 1000) as i32;
        let y0 = ((ny0.clamp(0, 1000) as i64 * out_h as i64) / 1000) as i32;
        let x1 = (((nx1.clamp(0, 1000) as i64 * out_w as i64) / 1000) as i32).min(out_w as i32 - 1);
        let y1 = (((ny1.clamp(0, 1000) as i64 * out_h as i64) / 1000) as i32).min(out_h as i32 - 1);
        if x1 - x0 < 6 || y1 - y0 < 6 {
            continue;
        }
        let color = SOM_PALETTE[idx % SOM_PALETTE.len()];
        draw_rect_outline(&mut img, x0, y0, x1, y1, color);
        draw_som_badge(&mut img, x0, y0, idx + 1, color);
    }

    if let Some([dx0, dy0, dx1, dy1]) = diff_box_norm {
        if dx1 > dx0 && dy1 > dy0 && !((dx1 - dx0) > 900 && (dy1 - dy0) > 900) {
            let x0 = ((dx0.clamp(0, 1000) as i64 * out_w as i64) / 1000) as i32;
            let y0 = ((dy0.clamp(0, 1000) as i64 * out_h as i64) / 1000) as i32;
            let x1 = (((dx1.clamp(0, 1000) as i64 * out_w as i64) / 1000) as i32).min(out_w as i32 - 1);
            let y1 = (((dy1.clamp(0, 1000) as i64 * out_h as i64) / 1000) as i32).min(out_h as i32 - 1);
            if x1 - x0 >= 6 && y1 - y0 >= 6 {
                draw_rect_outline(&mut img, x0, y0, x1, y1, [0, 229, 255]);
            }
        }
    }

    let mut out = Vec::new();
    let mut encoder = JpegEncoder::new_with_quality(&mut out, quality.clamp(1, 100));
    encoder
        .encode(img.as_raw(), out_w, out_h, ExtendedColorType::Rgb8)
        .map_err(|err| PlatformError::Image(err.to_string()))?;
    Ok((out, out_w, out_h))
}

/// Stateful 16x16 grid tile-delta tracker that skips static screens and emits
/// padded ROI JPEG crops for localized UI updates.
#[derive(Debug, Clone)]
pub struct TileDeltaTracker {
    grid_size: usize,
    pixel_diff_threshold: f32,
    tile_change_threshold: f32,
    min_frame_change_ratio: f32,
    dhash_skip_distance: u32,
    roi_padding_px: u32,
    keyframe_interval: Duration,
    jpeg_quality: u8,

    prev_gray_small: Option<Vec<f32>>,
    prev_size: Option<(u32, u32)>,
    prev_dhash: String,
    last_keyframe_at: Option<Instant>,
    last_full_jpeg_bytes: u64,

    frames_seen: u64,
    frames_skipped: u64,
    frames_roi: u64,
    bytes_seen: u64,
    bytes_emitted: u64,
}

impl Default for TileDeltaTracker {
    fn default() -> Self {
        Self::new()
    }
}

impl TileDeltaTracker {
    pub fn new() -> Self {
        Self {
            grid_size: DEFAULT_GRID_SIZE,
            pixel_diff_threshold: DEFAULT_PIXEL_DIFF_THRESHOLD,
            tile_change_threshold: DEFAULT_TILE_CHANGE_THRESHOLD,
            min_frame_change_ratio: DEFAULT_MIN_FRAME_CHANGE_RATIO,
            dhash_skip_distance: DEFAULT_DHASH_SKIP_DISTANCE,
            roi_padding_px: DEFAULT_ROI_PADDING_PX,
            keyframe_interval: Duration::from_secs(DEFAULT_KEYFRAME_INTERVAL_SECS),
            jpeg_quality: DEFAULT_JPEG_QUALITY,
            prev_gray_small: None,
            prev_size: None,
            prev_dhash: String::new(),
            last_keyframe_at: None,
            last_full_jpeg_bytes: 0,
            frames_seen: 0,
            frames_skipped: 0,
            frames_roi: 0,
            bytes_seen: 0,
            bytes_emitted: 0,
        }
    }

    pub fn with_keyframe_interval(mut self, interval: Duration) -> Self {
        self.keyframe_interval = interval;
        self
    }

    pub fn with_jpeg_quality(mut self, quality: u8) -> Self {
        self.jpeg_quality = quality.clamp(1, 100);
        self
    }

    pub fn with_roi_padding(mut self, padding_px: u32) -> Self {
        self.roi_padding_px = padding_px;
        self
    }

    pub fn reset(&mut self) {
        self.prev_gray_small = None;
        self.prev_size = None;
        self.prev_dhash.clear();
        self.last_keyframe_at = None;
        self.last_full_jpeg_bytes = 0;
        self.frames_seen = 0;
        self.frames_skipped = 0;
        self.frames_roi = 0;
        self.bytes_seen = 0;
        self.bytes_emitted = 0;
    }

    /// Analyze an incoming RGB frame using the current monotonic clock.
    pub fn ingest(
        &mut self,
        width: u32,
        height: u32,
        rgb: &[u8],
    ) -> Result<DeltaResult, PlatformError> {
        self.ingest_at(width, height, rgb, Instant::now())
    }

    /// Analyze an incoming RGB frame using an explicit timestamp (useful for deterministic tests).
    pub fn ingest_at(
        &mut self,
        width: u32,
        height: u32,
        rgb: &[u8],
        now: Instant,
    ) -> Result<DeltaResult, PlatformError> {
        let expected = (width as usize)
            .checked_mul(height as usize)
            .and_then(|px| px.checked_mul(3))
            .ok_or_else(|| PlatformError::InvalidArg("frame dimensions overflow".into()))?;
        if width == 0 || height == 0 {
            return Err(PlatformError::InvalidArg(
                "frame width and height must be positive".into(),
            ));
        }
        if rgb.len() < expected {
            return Err(PlatformError::InvalidArg(format!(
                "rgb buffer too small: got {} bytes, need {expected}",
                rgb.len()
            )));
        }

        let gray = rgb_to_gray_image(width, height, &rgb[..expected])?;
        let dhash = compute_dhash_gray(&gray);

        let sample_side = (self.grid_size * DEFAULT_TILE_SAMPLES) as u32;
        let gray_small_img = resize(&gray, sample_side, sample_side, FilterType::Triangle);
        let gray_small: Vec<f32> = gray_small_img.as_raw().iter().map(|&v| v as f32).collect();

        self.frames_seen += 1;

        let resolution_changed = self.prev_size != Some((width, height));
        let keyframe_due = self
            .last_keyframe_at
            .map(|t| now.saturating_duration_since(t) >= self.keyframe_interval)
            .unwrap_or(true);

        if self.prev_gray_small.is_none() || resolution_changed || keyframe_due {
            let jpeg = encode_jpeg_rgb(width, height, &rgb[..expected], self.jpeg_quality)?;
            let jpeg_len = jpeg.len() as u64;
            self.prev_gray_small = Some(gray_small);
            self.prev_size = Some((width, height));
            self.prev_dhash = dhash.clone();
            self.last_keyframe_at = Some(now);
            self.last_full_jpeg_bytes = jpeg_len;
            self.bytes_seen += jpeg_len;
            self.bytes_emitted += jpeg_len;

            return Ok(DeltaResult {
                changed: true,
                skipped: false,
                full_frame: true,
                dhash,
                change_ratio: 1.0,
                roi_box: Some([0, 0, width, height]),
                jpeg_bytes: jpeg,
                width,
                height,
                frames_seen: self.frames_seen,
                frames_skipped: self.frames_skipped,
            });
        }

        let prev = self.prev_gray_small.as_ref().expect("checked is_some");
        let side = sample_side as usize;
        let total_samples = side * side;
        let mut changed_mask = vec![false; total_samples];
        let mut changed_count = 0usize;

        for (idx, (&cur_px, &prev_px)) in gray_small.iter().zip(prev.iter()).enumerate() {
            if (cur_px - prev_px).abs() > self.pixel_diff_threshold {
                changed_mask[idx] = true;
                changed_count += 1;
            }
        }

        let overall_ratio = changed_count as f64 / total_samples as f64;
        let ham = hamming_distance(&dhash, &self.prev_dhash);

        if overall_ratio < self.min_frame_change_ratio as f64 && ham <= self.dhash_skip_distance {
            self.frames_skipped += 1;
            self.bytes_seen += self.last_full_jpeg_bytes;
            return Ok(DeltaResult {
                changed: false,
                skipped: true,
                full_frame: false,
                dhash,
                change_ratio: overall_ratio,
                roi_box: None,
                jpeg_bytes: Vec::new(),
                width,
                height,
                frames_seen: self.frames_seen,
                frames_skipped: self.frames_skipped,
            });
        }

        let tile = DEFAULT_TILE_SAMPLES;
        let tile_pixels = (tile * tile) as f32;
        let mut min_tx = self.grid_size;
        let mut min_ty = self.grid_size;
        let mut max_tx = 0usize;
        let mut max_ty = 0usize;
        let mut any_tile = false;

        for ty in 0..self.grid_size {
            for tx in 0..self.grid_size {
                let mut tile_changed = 0u32;
                let y_start = ty * tile;
                let x_start = tx * tile;
                for dy in 0..tile {
                    let row_offset = (y_start + dy) * side + x_start;
                    for dx in 0..tile {
                        if changed_mask[row_offset + dx] {
                            tile_changed += 1;
                        }
                    }
                }
                if (tile_changed as f32 / tile_pixels) >= self.tile_change_threshold {
                    any_tile = true;
                    min_tx = min_tx.min(tx);
                    min_ty = min_ty.min(ty);
                    max_tx = max_tx.max(tx);
                    max_ty = max_ty.max(ty);
                }
            }
        }

        if !any_tile {
            self.frames_skipped += 1;
            self.bytes_seen += self.last_full_jpeg_bytes;
            return Ok(DeltaResult {
                changed: false,
                skipped: true,
                full_frame: false,
                dhash,
                change_ratio: overall_ratio,
                roi_box: None,
                jpeg_bytes: Vec::new(),
                width,
                height,
                frames_seen: self.frames_seen,
                frames_skipped: self.frames_skipped,
            });
        }

        let cell_w = width as f64 / self.grid_size as f64;
        let cell_h = height as f64 / self.grid_size as f64;
        let pad = self.roi_padding_px as i64;
        let left = ((min_tx as f64 * cell_w) as i64 - pad).max(0) as u32;
        let top = ((min_ty as f64 * cell_h) as i64 - pad).max(0) as u32;
        let right = (((max_tx + 1) as f64 * cell_w).ceil() as i64 + pad).min(width as i64) as u32;
        let bottom = (((max_ty + 1) as f64 * cell_h).ceil() as i64 + pad).min(height as i64) as u32;

        let roi_w = right.saturating_sub(left).max(1);
        let roi_h = bottom.saturating_sub(top).max(1);
        let roi_area_frac = (roi_w as f64 * roi_h as f64) / (width as f64 * height as f64);

        self.prev_gray_small = Some(gray_small);
        self.prev_size = Some((width, height));
        self.prev_dhash = dhash.clone();

        if roi_area_frac < MAX_ROI_AREA_FRAC {
            let full_img = RgbImage::from_raw(width, height, rgb[..expected].to_vec())
                .ok_or_else(|| PlatformError::Image("failed to construct rgb image".into()))?;
            let cropped = crop_imm(&full_img, left, top, roi_w, roi_h).to_image();
            let jpeg = encode_jpeg_rgb(roi_w, roi_h, cropped.as_raw(), self.jpeg_quality)?;
            let jpeg_len = jpeg.len() as u64;
            self.frames_roi += 1;
            self.bytes_seen += self.last_full_jpeg_bytes.max(jpeg_len);
            self.bytes_emitted += jpeg_len;

            Ok(DeltaResult {
                changed: true,
                skipped: false,
                full_frame: false,
                dhash,
                change_ratio: overall_ratio,
                roi_box: Some([left, top, right, bottom]),
                jpeg_bytes: jpeg,
                width,
                height,
                frames_seen: self.frames_seen,
                frames_skipped: self.frames_skipped,
            })
        } else {
            let jpeg = encode_jpeg_rgb(width, height, &rgb[..expected], self.jpeg_quality)?;
            let jpeg_len = jpeg.len() as u64;
            self.last_keyframe_at = Some(now);
            self.last_full_jpeg_bytes = jpeg_len;
            self.bytes_seen += jpeg_len;
            self.bytes_emitted += jpeg_len;

            Ok(DeltaResult {
                changed: true,
                skipped: false,
                full_frame: true,
                dhash,
                change_ratio: overall_ratio,
                roi_box: Some([0, 0, width, height]),
                jpeg_bytes: jpeg,
                width,
                height,
                frames_seen: self.frames_seen,
                frames_skipped: self.frames_skipped,
            })
        }
    }

    pub fn skip_rate(&self) -> f64 {
        if self.frames_seen == 0 {
            0.0
        } else {
            self.frames_skipped as f64 / self.frames_seen as f64
        }
    }

    pub fn byte_savings_rate(&self) -> f64 {
        if self.bytes_seen == 0 {
            0.0
        } else {
            self.bytes_seen.saturating_sub(self.bytes_emitted) as f64 / self.bytes_seen as f64
        }
    }

    pub fn stats(&self) -> DeltaStats {
        let bytes_saved = self.bytes_seen.saturating_sub(self.bytes_emitted);
        DeltaStats {
            frames_seen: self.frames_seen,
            frames_skipped: self.frames_skipped,
            frames_roi: self.frames_roi,
            skip_rate: self.skip_rate(),
            bytes_seen: self.bytes_seen,
            bytes_emitted: self.bytes_emitted,
            bytes_saved,
            byte_savings_rate: self.byte_savings_rate(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_patterned_rgb(width: u32, height: u32) -> Vec<u8> {
        let mut buf = Vec::with_capacity((width * height * 3) as usize);
        for y in 0..height {
            for x in 0..width {
                let r = ((x * 3 + y * 5) % 256) as u8;
                let g = ((x * 7 + y * 2) % 256) as u8;
                let b = ((x * 11 + y * 13) % 256) as u8;
                buf.extend_from_slice(&[r, g, b]);
            }
        }
        buf
    }

    fn fill_rect(buf: &mut [u8], width: u32, x0: u32, y0: u32, x1: u32, y1: u32, color: [u8; 3]) {
        for y in y0..y1 {
            for x in x0..x1 {
                let idx = ((y * width + x) * 3) as usize;
                buf[idx..idx + 3].copy_from_slice(&color);
            }
        }
    }

    #[test]
    fn dhash_and_hamming_distance() {
        let mut grad = Vec::with_capacity(64 * 64 * 3);
        for _y in 0..64 {
            for x in 0..64 {
                let v = (x * 4).min(255) as u8;
                grad.extend_from_slice(&[v, v, v]);
            }
        }
        let h_inc = compute_dhash_rgb(64, 64, &grad);
        assert_eq!(h_inc.len(), 16);
        assert_eq!(h_inc, "ffffffffffffffff");
        assert_eq!(hamming_distance(&h_inc, &h_inc), 0);
        assert_eq!(hamming_distance("ffffffffffffffff", "0000000000000000"), 64);
        assert_eq!(hamming_distance("000000000000000f", "0000000000000000"), 4);
        assert_eq!(hamming_distance("abc", "abcd"), 64);
        assert_eq!(hamming_distance("", ""), 64);
    }

    #[test]
    fn delta_tracker_lifecycle() {
        let mut tracker = TileDeltaTracker::new();
        let t0 = Instant::now();
        let base = make_patterned_rgb(640, 480);

        // 1. First frame -> full keyframe.
        let r1 = tracker.ingest_at(640, 480, &base, t0).unwrap();
        assert!(r1.changed);
        assert!(!r1.skipped);
        assert!(r1.full_frame);
        assert_eq!(r1.roi_box, Some([0, 0, 640, 480]));
        assert!(!r1.jpeg_bytes.is_empty());
        let full_len = r1.jpeg_bytes.len();

        // 2. Identical frame -> skipped with zero bytes.
        let r2 = tracker
            .ingest_at(640, 480, &base, t0 + Duration::from_secs(1))
            .unwrap();
        assert!(!r2.changed);
        assert!(r2.skipped);
        assert!(!r2.full_frame);
        assert_eq!(r2.roi_box, None);
        assert!(r2.jpeg_bytes.is_empty());
        assert_eq!(r2.frames_skipped, 1);

        // 3. Localized rectangle -> cropped ROI JPEG smaller than full keyframe.
        let mut modified = base.clone();
        fill_rect(&mut modified, 640, 120, 100, 220, 200, [255, 255, 255]);
        let r3 = tracker
            .ingest_at(640, 480, &modified, t0 + Duration::from_secs(2))
            .unwrap();
        assert!(r3.changed);
        assert!(!r3.skipped);
        assert!(!r3.full_frame);
        let roi = r3.roi_box.expect("expected ROI box");
        assert!(roi[0] <= 120 && roi[1] <= 100 && roi[2] >= 220 && roi[3] >= 200);
        assert!(
            r3.jpeg_bytes.len() < full_len,
            "expected ROI JPEG ({}) < full JPEG ({})",
            r3.jpeg_bytes.len(),
            full_len
        );

        // 4. Periodic keyframe after 30s -> full frame even if unchanged.
        let r4 = tracker
            .ingest_at(640, 480, &modified, t0 + Duration::from_secs(31))
            .unwrap();
        assert!(r4.changed);
        assert!(r4.full_frame);
        assert_eq!(r4.roi_box, Some([0, 0, 640, 480]));

        // 5. Resolution change -> forces full frame immediately.
        let small = make_patterned_rgb(320, 240);
        let r5 = tracker
            .ingest_at(320, 240, &small, t0 + Duration::from_secs(32))
            .unwrap();
        assert!(r5.changed);
        assert!(r5.full_frame);
        assert_eq!(r5.width, 320);
        assert_eq!(r5.height, 240);
        assert_eq!(r5.roi_box, Some([0, 0, 320, 240]));

        let stats = tracker.stats();
        assert_eq!(stats.frames_seen, 5);
        assert_eq!(stats.frames_skipped, 1);
        assert_eq!(stats.frames_roi, 1);
        assert!(tracker.skip_rate() > 0.0);
        assert!(tracker.byte_savings_rate() > 0.0);
    }

    #[test]
    fn prepare_vlm_frame_resizes_and_draws_som_boxes() {
        let rgb = make_patterned_rgb(1920, 1080);
        let elems = vec![
            UiElementInfo {
                name: "Apple Music".into(),
                control_type: "Button".into(),
                norm_rect: [340, 950, 395, 995],
            },
            UiElementInfo {
                name: "Giant Root Panel".into(),
                control_type: "Pane".into(),
                norm_rect: [0, 0, 990, 990],
            },
        ];
        let (jpeg_plain, w1, h1) = prepare_vlm_frame_rgb(1920, 1080, &rgb, &[], 1280, 720, 72).unwrap();
        let (jpeg_som, w2, h2) = prepare_vlm_frame_rgb(1920, 1080, &rgb, &elems, 1280, 720, 72).unwrap();
        assert_eq!((w1, h1), (1280, 720));
        assert_eq!((w2, h2), (1280, 720));
        assert!(!jpeg_som.is_empty());
        assert_ne!(jpeg_plain, jpeg_som, "SoM badge & outline must visibly annotate the frame");
    }

    #[test]
    fn action_diff_distinguishes_local_hit_from_distant_blink() {
        let before = vec![20u8; 200 * 200 * 3];
        // Case A: tiny 2x2 clock/cursor blink at (190,10), far from click (500,500)=(100,100)
        let mut after_blink = before.clone();
        for y in 10..12 {
            for x in 190..192 {
                let i = (y * 200 + x) * 3;
                after_blink[i] = 255;
                after_blink[i + 1] = 255;
                after_blink[i + 2] = 255;
            }
        }
        let rep_blink = compute_action_diff_rgb(200, 200, &before, &after_blink, Some((500, 500)), 80);
        assert_eq!(rep_blink.local_roi_ratio, Some(0.0));
        assert!(rep_blink.global_changed_ratio < 0.005);

        // Case B: real 30x30 UI update centered on (100,100)
        let mut after_hit = before.clone();
        for y in 85..115 {
            for x in 85..115 {
                let i = (y * 200 + x) * 3;
                after_hit[i] = 240;
                after_hit[i + 1] = 240;
                after_hit[i + 2] = 240;
            }
        }
        let rep_hit = compute_action_diff_rgb(200, 200, &before, &after_hit, Some((500, 500)), 80);
        assert!(rep_hit.local_roi_ratio.unwrap_or(0.0) > 0.1);
        assert!(rep_hit.changed_bbox_norm.is_some());
    }

    #[test]
    fn prepare_vlm_frame_with_diff_draws_change_box() {
        let rgb = make_patterned_rgb(640, 360);
        let (plain, _, _) = prepare_vlm_frame_with_diff_rgb(640, 360, &rgb, &[], None, 640, 360, 72).unwrap();
        let (with_box, _, _) = prepare_vlm_frame_with_diff_rgb(
            640,
            360,
            &rgb,
            &[],
            Some([200, 200, 400, 400]),
            640,
            360,
            72,
        )
        .unwrap();
        assert_ne!(plain, with_box);
    }
}
