//! STIME v3 frame timing metadata carried in H.264 SEI NAL units.
//!
//! The layout mirrors the Skydive STIME v3 payload:
//! `payloadType=5`, `payloadSize=40`, a 16-byte UUID
//! (`768bb58b6d65473fa68d5354494d4503`), NTP seconds, NTP fraction, elapsed
//! microseconds and the version marker `1 << 63`. The payload is escaped with
//! emulation-prevention bytes exactly like an H.264 RBSP.

use std::collections::VecDeque;
use std::sync::Mutex;

/// Largest valid capture reference (exclusive), matching the Skydive JSON
/// contract's `< 2^53` bound.
pub const MAX_CAPTURE_REFERENCE: u64 = 1 << 53;

const STIME_PAYLOAD_TYPE: u8 = 5;
const STIME_PAYLOAD_SIZE: usize = 40;
const STIME_UUID: [u8; 16] = [
    0x76, 0x8b, 0xb5, 0x8b, 0x6d, 0x65, 0x47, 0x3f, 0xa6, 0x8d, 0x53, 0x54, 0x49, 0x4d, 0x45, 0x03,
];
const STIME_VERSION_MARKER: u64 = 1 << 63;
const MAX_RECENT_STAMPS: usize = 64;
const MAX_SEI_NAL_BYTES: usize = 65_536;

/// A decoded STIME timing record.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FrameTiming {
    /// Capture time in Unix epoch milliseconds (`input_video_capture_ntp_ms`).
    pub capture_ms: u64,
    /// Monotonic elapsed microseconds reported by the sender.
    pub elapsed_us: u64,
}

/// A frame stamp retained by [`FrameIndex`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FrameStamp {
    pub capture_ms: u64,
    pub elapsed_us: u64,
    /// Context generation in which this frame was captured. A new instruction
    /// increments the generation before frames are recorded for it.
    pub generation: u64,
}

/// Snapshot of the bounded frame index.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FrameIndexStats {
    pub count: u64,
    pub generation: u64,
    pub recent_len: usize,
    pub last_capture_ms: Option<u64>,
}

/// Encode a STIME v3 SEI NAL unit (without an Annex-B start code).
///
/// `capture_ms` is Unix epoch milliseconds, matching Skydive's
/// `input_video_capture_ntp_ms` field.
pub fn encode_stime_nal(capture_ms: u64, elapsed_us: u64) -> Vec<u8> {
    let seconds = (capture_ms / 1000) as u32;
    let millis = capture_ms % 1000;
    let fraction = (millis << 32).div_ceil(1000) as u32;

    let mut data = Vec::with_capacity(STIME_PAYLOAD_SIZE + 2);
    data.push(STIME_PAYLOAD_TYPE);
    data.push(STIME_PAYLOAD_SIZE as u8);
    data.extend_from_slice(&STIME_UUID);
    data.extend_from_slice(&seconds.to_be_bytes());
    data.extend_from_slice(&fraction.to_be_bytes());
    data.extend_from_slice(&elapsed_us.to_be_bytes());
    data.extend_from_slice(&STIME_VERSION_MARKER.to_be_bytes());

    let mut nal = Vec::with_capacity(64);
    nal.push(0x06); // NAL header: SEI, non-IDR
    let mut zeros = 0usize;
    for byte in data {
        if zeros == 2 && byte <= 3 {
            nal.push(0x03);
            zeros = 0;
        }
        nal.push(byte);
        zeros = if byte == 0 { zeros + 1 } else { 0 };
    }
    nal.push(0x80); // rbsp_trailing_bits
    nal
}

/// Decode a STIME v3 SEI NAL unit.
///
/// Accepts a raw NAL unit (RTP payload form) as well as Annex-B input with a
/// three- or four-byte start code. Returns `None` for any other NAL type or a
/// malformed/non-STIME SEI message.
pub fn parse_stime_nal(nal_input: &[u8]) -> Option<FrameTiming> {
    let nal = strip_annexb_start_code(nal_input);
    if nal.len() < 2 || (nal[0] & 0x1f) != 6 {
        return None;
    }

    let rbsp = remove_emulation_prevention(&nal[1..]);
    parse_sei_messages(&rbsp)
}

fn strip_annexb_start_code(mut input: &[u8]) -> &[u8] {
    if input.starts_with(&[0, 0, 0, 1]) {
        input = &input[4..];
    } else if input.starts_with(&[0, 0, 1]) {
        input = &input[3..];
    }
    input
}

fn remove_emulation_prevention(ebsp: &[u8]) -> Vec<u8> {
    let mut rbsp = Vec::with_capacity(ebsp.len());
    let mut zeros = 0usize;
    for &byte in ebsp {
        if zeros == 2 && byte == 3 {
            zeros = 0;
            continue;
        }
        rbsp.push(byte);
        zeros = if byte == 0 { zeros + 1 } else { 0 };
    }
    rbsp
}

fn parse_sei_messages(rbsp: &[u8]) -> Option<FrameTiming> {
    let mut i = 0usize;
    while i < rbsp.len() {
        // rbsp_trailing_bits: a stop bit followed by zero padding.
        if rbsp[i] == 0x80 {
            break;
        }

        let mut payload_type = 0usize;
        loop {
            let byte = *rbsp.get(i)?;
            i += 1;
            payload_type = payload_type.checked_add(byte as usize)?;
            if byte != 0xff {
                break;
            }
        }

        let mut payload_size = 0usize;
        loop {
            let byte = *rbsp.get(i)?;
            i += 1;
            payload_size = payload_size.checked_add(byte as usize)?;
            if byte != 0xff {
                break;
            }
        }

        let end = i.checked_add(payload_size)?;
        let payload = rbsp.get(i..end)?;
        i = end;

        if payload_type == STIME_PAYLOAD_TYPE as usize
            && payload.len() >= STIME_PAYLOAD_SIZE
            && payload[..STIME_UUID.len()] == STIME_UUID
        {
            let seconds = u32::from_be_bytes(payload[16..20].try_into().ok()?) as u64;
            let fraction = u32::from_be_bytes(payload[20..24].try_into().ok()?) as u64;
            let elapsed_us = u64::from_be_bytes(payload[24..32].try_into().ok()?);
            let marker = u64::from_be_bytes(payload[32..40].try_into().ok()?);
            if marker & STIME_VERSION_MARKER == 0 {
                return None;
            }
            let capture_ms = seconds
                .checked_mul(1000)?
                .checked_add((fraction.checked_mul(1000)?) >> 32)?;
            return Some(FrameTiming {
                capture_ms,
                elapsed_us,
            });
        }
    }
    None
}

/// Extracts STIME timing records from H.264 RTP payloads.
///
/// Handles single-NAL packets, STAP-A aggregates and FU-A fragmentation. Only
/// timing SEI payloads are assembled; media payloads are left untouched for
/// forwarding. Sequence-loss recovery is intentionally simple: a new start or
/// end fragment replaces an incomplete timing fragment.
#[derive(Debug, Default, Clone)]
pub struct H264RtpDepacketizer {
    fua: Option<Vec<u8>>,
}

impl H264RtpDepacketizer {
    pub fn new() -> Self {
        Self::default()
    }

    /// Inspect one RTP payload. Returns timing metadata when a complete STIME
    /// SEI NAL unit was present in this packet (or completed a fragmented one).
    pub fn push_rtp_payload(&mut self, payload: &[u8]) -> Option<FrameTiming> {
        let first = *payload.first()?;
        let nal_type = first & 0x1f;
        match nal_type {
            1..=23 => {
                self.fua = None;
                if nal_type == 6 {
                    parse_stime_nal(payload)
                } else {
                    None
                }
            }
            24 => {
                self.fua = None;
                parse_stap_a_timing(payload)
            }
            28 => self.push_fua(payload),
            _ => {
                self.fua = None;
                None
            }
        }
    }

    fn push_fua(&mut self, payload: &[u8]) -> Option<FrameTiming> {
        if payload.len() < 3 {
            self.fua = None;
            return None;
        }
        let indicator = payload[0];
        let header = payload[1];
        let start = header & 0x80 != 0;
        let end = header & 0x40 != 0;
        let nal_type = header & 0x1f;

        if nal_type != 6 {
            self.fua = None;
            return None;
        }

        if start {
            let mut assembled = Vec::with_capacity(64);
            assembled.push((indicator & 0xe0) | 6);
            assembled.extend_from_slice(&payload[2..]);
            if assembled.len() > MAX_SEI_NAL_BYTES {
                self.fua = None;
                return None;
            }
            if end {
                self.fua = None;
                return parse_stime_nal(&assembled);
            }
            self.fua = Some(assembled);
            return None;
        }

        let mut assembled = self.fua.take()?;
        assembled.extend_from_slice(&payload[2..]);
        if assembled.len() > MAX_SEI_NAL_BYTES {
            return None;
        }
        if end {
            parse_stime_nal(&assembled)
        } else {
            self.fua = Some(assembled);
            None
        }
    }
}

fn parse_stap_a_timing(payload: &[u8]) -> Option<FrameTiming> {
    let mut i = 1usize;
    while i + 2 <= payload.len() {
        let size = u16::from_be_bytes([payload[i], payload[i + 1]]) as usize;
        i += 2;
        if size == 0 || i + size > payload.len() {
            return None;
        }
        let nal = &payload[i..i + size];
        i += size;
        if nal[0] & 0x1f == 6 {
            if let Some(timing) = parse_stime_nal(nal) {
                return Some(timing);
            }
        }
    }
    None
}

/// One complete H.264 access unit reconstructed from RTP packets.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompletedAccessUnit {
    /// Annex-B framed NAL units (`00 00 00 01 ...`), including any STIME SEI,
    /// parameter sets and picture NAL units that belonged to this timestamp.
    pub annexb: Vec<u8>,
    /// First STIME timing record found in this access unit, if present.
    pub timing: Option<FrameTiming>,
}

/// Reassembles H.264 RTP payloads (single NAL, STAP-A and FU-A) into Annex-B
/// access units. An access unit is flushed on the RTP marker bit or when the
/// RTP timestamp changes. Oversized units are dropped and require a later
/// marker/timestamp boundary before a new unit is accepted.
#[derive(Debug, Clone)]
pub struct H264RtpAssembler {
    current_timestamp: Option<u32>,
    current: Vec<u8>,
    timing: Option<FrameTiming>,
    fua: Option<Vec<u8>>,
    dropped: bool,
    max_access_unit_bytes: usize,
    max_nal_bytes: usize,
}

impl Default for H264RtpAssembler {
    fn default() -> Self {
        Self::with_limits(8 * 1024 * 1024, 1024 * 1024)
    }
}

impl H264RtpAssembler {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn with_limits(max_access_unit_bytes: usize, max_nal_bytes: usize) -> Self {
        Self {
            current_timestamp: None,
            current: Vec::new(),
            timing: None,
            fua: None,
            dropped: false,
            max_access_unit_bytes: max_access_unit_bytes.max(1),
            max_nal_bytes: max_nal_bytes.max(1),
        }
    }

    /// Push one H.264 RTP payload. Returns every access unit completed by this
    /// packet (normally zero or one; a timestamp switch can flush the prior
    /// unit before the current packet's unit is later completed).
    pub fn push_rtp_payload(
        &mut self,
        rtp_timestamp: u32,
        marker: bool,
        payload: &[u8],
    ) -> Vec<CompletedAccessUnit> {
        let mut completed = Vec::new();
        if self.current_timestamp != Some(rtp_timestamp) {
            if let Some(unit) = self.take_current() {
                completed.push(unit);
            }
            self.current_timestamp = Some(rtp_timestamp);
        }

        if !payload.is_empty() {
            let nal_type = payload[0] & 0x1f;
            match nal_type {
                1..=23 => {
                    self.fua = None;
                    self.append_nal(payload);
                }
                24 => {
                    self.fua = None;
                    self.append_stap_a(payload);
                }
                28 => self.push_fua(payload),
                _ => {
                    self.fua = None;
                }
            }
        }

        if marker {
            if let Some(unit) = self.take_current() {
                completed.push(unit);
            }
        }
        completed
    }

    fn append_stap_a(&mut self, payload: &[u8]) {
        let mut index = 1usize;
        while index + 2 <= payload.len() {
            let size = u16::from_be_bytes([payload[index], payload[index + 1]]) as usize;
            index += 2;
            if size == 0 || index + size > payload.len() {
                break;
            }
            self.append_nal(&payload[index..index + size]);
            index += size;
        }
    }

    fn push_fua(&mut self, payload: &[u8]) {
        if payload.len() < 3 {
            self.fua = None;
            return;
        }
        let indicator = payload[0];
        let header = payload[1];
        let start = header & 0x80 != 0;
        let end = header & 0x40 != 0;
        let nal_type = header & 0x1f;
        if nal_type == 0 {
            self.fua = None;
            return;
        }

        if start {
            let mut nal = Vec::with_capacity(payload.len());
            nal.push((indicator & 0xe0) | nal_type);
            nal.extend_from_slice(&payload[2..]);
            if nal.len() > self.max_nal_bytes {
                self.fua = None;
                self.drop_current();
                return;
            }
            if end {
                self.fua = None;
                self.append_nal(&nal);
            } else {
                self.fua = Some(nal);
            }
            return;
        }

        let Some(mut nal) = self.fua.take() else {
            return;
        };
        nal.extend_from_slice(&payload[2..]);
        if nal.len() > self.max_nal_bytes {
            self.drop_current();
            return;
        }
        if end {
            self.append_nal(&nal);
        } else {
            self.fua = Some(nal);
        }
    }

    fn append_nal(&mut self, nal: &[u8]) {
        if self.dropped || nal.is_empty() || nal.len() > self.max_nal_bytes {
            if nal.len() > self.max_nal_bytes {
                self.drop_current();
            }
            return;
        }
        let needed = 4usize.saturating_add(nal.len());
        if self.current.len().saturating_add(needed) > self.max_access_unit_bytes {
            self.drop_current();
            return;
        }
        self.current.extend_from_slice(&[0, 0, 0, 1]);
        self.current.extend_from_slice(nal);
        if self.timing.is_none() && nal[0] & 0x1f == 6 {
            self.timing = parse_stime_nal(nal);
        }
    }

    fn drop_current(&mut self) {
        self.current.clear();
        self.timing = None;
        self.fua = None;
        self.dropped = true;
    }

    fn take_current(&mut self) -> Option<CompletedAccessUnit> {
        self.current_timestamp = None;
        self.fua = None;
        let dropped = std::mem::take(&mut self.dropped);
        let timing = self.timing.take();
        let annexb = std::mem::take(&mut self.current);
        if dropped || annexb.is_empty() {
            None
        } else {
            Some(CompletedAccessUnit { annexb, timing })
        }
    }
}

/// Iterate over the NAL units of an Annex-B byte stream. If the input has no
/// Annex-B start code it is returned as one NAL unit (useful for raw NALs).
pub fn h264_annexb_nal_units(annexb: &[u8]) -> Vec<&[u8]> {
    let mut units = Vec::new();
    let mut cursor = 0usize;
    let mut nal_start: Option<usize> = None;
    while cursor + 2 < annexb.len() {
        let three = annexb[cursor] == 0 && annexb[cursor + 1] == 0 && annexb[cursor + 2] == 1;
        let four = cursor + 3 < annexb.len()
            && annexb[cursor] == 0
            && annexb[cursor + 1] == 0
            && annexb[cursor + 2] == 0
            && annexb[cursor + 3] == 1;
        if three || four {
            let start = cursor + if four { 4 } else { 3 };
            if let Some(previous) = nal_start {
                if cursor > previous {
                    units.push(&annexb[previous..cursor]);
                }
            }
            nal_start = Some(start);
            cursor = start;
            continue;
        }
        cursor += 1;
    }
    if let Some(start) = nal_start {
        if start < annexb.len() {
            units.push(&annexb[start..]);
        }
    } else if !annexb.is_empty() {
        units.push(annexb);
    }
    units
}

/// Returns the H.264 NAL unit type of every NAL in an Annex-B access unit.
pub fn h264_annexb_nal_types(annexb: &[u8]) -> Vec<u8> {
    h264_annexb_nal_units(annexb)
        .into_iter()
        .filter_map(|nal| nal.first().map(|byte| byte & 0x1f))
        .collect()
}

#[derive(Debug)]
struct FrameIndexInner {
    recent: VecDeque<FrameStamp>,
    generation: u64,
    count: u64,
    last_capture_ms: Option<u64>,
}

/// Bounded, thread-safe index of recently captured frames.
///
/// It stores only timing metadata, never pixels, and retains at most the last
/// 64 stamps. [`FrameIndex::invalidate`] clears lookup visibility and advances
/// the context generation while keeping the monotonic capture watermark.
#[derive(Debug)]
pub struct FrameIndex {
    inner: Mutex<FrameIndexInner>,
}

impl Default for FrameIndex {
    fn default() -> Self {
        Self {
            inner: Mutex::new(FrameIndexInner {
                recent: VecDeque::with_capacity(MAX_RECENT_STAMPS),
                generation: 0,
                count: 0,
                last_capture_ms: None,
            }),
        }
    }
}

impl FrameIndex {
    pub fn new() -> Self {
        Self::default()
    }

    /// Record a frame timing record. Invalid, duplicate and out-of-order
    /// capture timestamps are ignored (`None`); otherwise the stored stamp is
    /// returned with its current generation.
    pub fn record(&self, timing: FrameTiming) -> Option<FrameStamp> {
        if timing.capture_ms == 0 || timing.capture_ms >= MAX_CAPTURE_REFERENCE {
            return None;
        }
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if let Some(last) = inner.last_capture_ms {
            if timing.capture_ms <= last {
                return None;
            }
        }
        inner.last_capture_ms = Some(timing.capture_ms);
        inner.count = inner.count.saturating_add(1);
        let stamp = FrameStamp {
            capture_ms: timing.capture_ms,
            elapsed_us: timing.elapsed_us,
            generation: inner.generation,
        };
        if inner.recent.len() == MAX_RECENT_STAMPS {
            inner.recent.pop_front();
        }
        inner.recent.push_back(stamp);
        Some(stamp)
    }

    /// Invalidate earlier frame context. Subsequent lookups return `None`
    /// until a new frame is recorded.
    pub fn invalidate(&self) {
        let mut inner = self
            .inner
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        inner.recent.clear();
        inner.generation = inner.generation.wrapping_add(1);
    }

    pub fn generation(&self) -> u64 {
        self.inner
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .generation
    }

    pub fn lookup(&self, capture_ms: u64) -> Option<FrameStamp> {
        let inner = self
            .inner
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        inner
            .recent
            .iter()
            .rev()
            .copied()
            .find(|stamp| stamp.capture_ms == capture_ms)
    }

    pub fn latest(&self) -> Option<FrameStamp> {
        let inner = self
            .inner
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        inner.recent.back().copied()
    }

    pub fn stats(&self) -> FrameIndexStats {
        let inner = self
            .inner
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        FrameIndexStats {
            count: inner.count,
            generation: inner.generation,
            recent_len: inner.recent.len(),
            last_capture_ms: inner.last_capture_ms,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const STAMP: u64 = 1_797_123_456_789;

    #[test]
    fn test_stime_nal_roundtrip_with_emulation_prevention() {
        // Pick values containing 0x000000 sequences so escaping is exercised.
        let stamps = [
            STAMP,
            1_700_000_000_000,
            0x0000_0100_0000,
            1_797_000_002_003,
        ];
        for stamp in stamps {
            let nal = encode_stime_nal(stamp, 0x0000_0002_0000);
            assert_eq!(nal[0], 0x06);
            assert_eq!(nal[nal.len() - 1], 0x80);
            let timing = parse_stime_nal(&nal).expect("STIME NAL should decode");
            assert_eq!(timing.capture_ms, stamp);
            assert_eq!(timing.elapsed_us, 0x0000_0002_0000);
        }
    }

    #[test]
    fn test_stime_nal_accepts_annexb_start_code() {
        let nal = encode_stime_nal(STAMP, 42);
        let mut annexb = vec![0, 0, 0, 1];
        annexb.extend_from_slice(&nal);
        assert_eq!(
            parse_stime_nal(&annexb),
            Some(FrameTiming {
                capture_ms: STAMP,
                elapsed_us: 42
            })
        );
        let mut three_byte = vec![0, 0, 1];
        three_byte.extend_from_slice(&nal);
        assert!(parse_stime_nal(&three_byte).is_some());
    }

    #[test]
    fn test_stime_parser_finds_message_after_other_sei() {
        // First SEI message: payloadType 1 (picture timing), payloadSize 2.
        let mut rbsp = vec![0x06, 1, 2, 0xaa, 0xbb];
        // Second SEI message is STIME. Strip NAL header/trailing bits and
        // unescape its payload into the SEI stream.
        let nal = encode_stime_nal(STAMP, 7);
        let inner = remove_emulation_prevention(&nal[1..nal.len() - 1]);
        rbsp.extend_from_slice(&inner);
        rbsp.push(0x80);
        assert_eq!(
            parse_stime_nal(&rbsp),
            Some(FrameTiming {
                capture_ms: STAMP,
                elapsed_us: 7
            })
        );
    }

    #[test]
    fn test_stime_parser_rejects_wrong_nal_type_uuid_and_truncation() {
        let mut nal = encode_stime_nal(STAMP, 1);
        assert!(parse_stime_nal(&nal).is_some());
        nal[0] = 0x65; // IDR slice, not SEI
        assert!(parse_stime_nal(&nal).is_none());
        let mut bad_uuid = encode_stime_nal(STAMP, 1);
        bad_uuid[5] ^= 0xff;
        // Re-escaping is not needed for this byte; decoded UUID differs.
        assert!(parse_stime_nal(&bad_uuid).is_none());
        let truncated = encode_stime_nal(STAMP, 1);
        assert!(parse_stime_nal(&truncated[..truncated.len() - 10]).is_none());
        assert!(parse_stime_nal(&[]).is_none());
    }

    #[test]
    fn test_h264_depacketizer_single_stap_and_fua() {
        let nal = encode_stime_nal(STAMP, 11);
        let mut depacketizer = H264RtpDepacketizer::new();
        assert_eq!(
            depacketizer.push_rtp_payload(&nal),
            Some(FrameTiming {
                capture_ms: STAMP,
                elapsed_us: 11
            })
        );

        // STAP-A with a fake IDR NAL before the STIME NAL.
        let mut stap = vec![0x78];
        let fake_idr = [0x65, 0x88, 0x84];
        stap.extend_from_slice(&(fake_idr.len() as u16).to_be_bytes());
        stap.extend_from_slice(&fake_idr);
        stap.extend_from_slice(&(nal.len() as u16).to_be_bytes());
        stap.extend_from_slice(&nal);
        assert_eq!(
            depacketizer.push_rtp_payload(&stap),
            Some(FrameTiming {
                capture_ms: STAMP,
                elapsed_us: 11
            })
        );

        // FU-A split into three fragments.
        let indicator = 0x7c; // F=0, NRI=3, type=28
        let first = [indicator, 0x80 | 6, nal[1]];
        assert_eq!(depacketizer.push_rtp_payload(&first), None);
        let second = [indicator, 6, nal[2], nal[3]];
        assert_eq!(depacketizer.push_rtp_payload(&second), None);
        let mut last = vec![indicator, 0x40 | 6];
        last.extend_from_slice(&nal[4..]);
        assert_eq!(
            depacketizer.push_rtp_payload(&last),
            Some(FrameTiming {
                capture_ms: STAMP,
                elapsed_us: 11
            })
        );
    }

    #[test]
    fn test_h264_depacketizer_ignores_non_timing_packets() {
        let mut depacketizer = H264RtpDepacketizer::new();
        assert!(depacketizer.push_rtp_payload(&[0x65, 1, 2, 3]).is_none());
        assert!(depacketizer
            .push_rtp_payload(&[0x78, 0, 3, 0x65, 1, 2])
            .is_none());
        assert!(depacketizer.push_rtp_payload(&[0x7c, 0x85]).is_none());
        assert!(depacketizer.push_rtp_payload(&[0x7c, 0x46, 1, 2]).is_none());
        assert!(depacketizer.push_rtp_payload(&[]).is_none());
    }

    #[test]
    fn test_frame_index_bounds_lookup_and_invalidation() {
        let index = FrameIndex::new();
        assert!(index
            .record(FrameTiming {
                capture_ms: 0,
                elapsed_us: 0
            })
            .is_none());
        assert!(index
            .record(FrameTiming {
                capture_ms: MAX_CAPTURE_REFERENCE,
                elapsed_us: 0
            })
            .is_none());
        let first = index
            .record(FrameTiming {
                capture_ms: 1000,
                elapsed_us: 5,
            })
            .expect("first frame");
        assert_eq!(first.generation, 0);
        assert!(index
            .record(FrameTiming {
                capture_ms: 1000,
                elapsed_us: 5
            })
            .is_none());
        assert!(index
            .record(FrameTiming {
                capture_ms: 999,
                elapsed_us: 5
            })
            .is_none());

        for n in 1..=70u64 {
            index.record(FrameTiming {
                capture_ms: 1000 + n,
                elapsed_us: n,
            });
        }
        let stats = index.stats();
        assert_eq!(stats.recent_len, MAX_RECENT_STAMPS);
        assert_eq!(stats.count, 71);
        assert!(index.lookup(1000).is_none());
        assert!(index.lookup(1006).is_none());
        assert!(index.lookup(1007).is_some());
        assert_eq!(index.latest().map(|s| s.capture_ms), Some(1070));

        index.invalidate();
        assert!(index.lookup(1070).is_none());
        assert!(index.latest().is_none());
        assert_eq!(index.generation(), 1);
        assert!(index
            .record(FrameTiming {
                capture_ms: 1069,
                elapsed_us: 1
            })
            .is_none());
        let fresh = index
            .record(FrameTiming {
                capture_ms: 1071,
                elapsed_us: 1,
            })
            .expect("post-invalidation frame");
        assert_eq!(fresh.generation, 1);
    }

    fn raw_nal(nal_type: u8, payload: &[u8]) -> Vec<u8> {
        let mut nal = vec![0x60 | (nal_type & 0x1f)];
        nal.extend_from_slice(payload);
        nal
    }

    fn stap_a(nals: &[Vec<u8>]) -> Vec<u8> {
        let mut payload = vec![0x78];
        for nal in nals {
            payload.extend_from_slice(&(nal.len() as u16).to_be_bytes());
            payload.extend_from_slice(nal);
        }
        payload
    }

    #[test]
    fn test_h264_assembler_combines_sei_idr_and_parameter_sets_until_marker() {
        let stamp = 1_797_123_456_789;
        let sei = encode_stime_nal(stamp, 55);
        let idr = raw_nal(5, &[0x88, 0x84, 0x21]);
        let mut assembler = H264RtpAssembler::new();
        assert!(assembler.push_rtp_payload(90_000, false, &sei).is_empty());
        let units = assembler.push_rtp_payload(90_000, true, &idr);
        assert_eq!(units.len(), 1);
        assert_eq!(
            units[0].timing,
            Some(FrameTiming {
                capture_ms: stamp,
                elapsed_us: 55
            })
        );
        assert_eq!(
            h264_annexb_nal_types(&units[0].annexb),
            vec![6, 5],
            "Annex-B must retain both SEI and IDR"
        );
        assert!(units[0].annexb.starts_with(&[0, 0, 0, 1, 0x06]));
    }

    #[test]
    fn test_h264_assembler_stap_a_and_fua_with_timing() {
        let stamp = 1_797_000_000_123;
        let sei = encode_stime_nal(stamp, 9);
        let sps = raw_nal(7, &[0x42, 0x00, 0x1f]);
        let pps = raw_nal(8, &[0xce, 0x3c, 0x80]);
        let idr = raw_nal(5, &[0xaa, 0xbb, 0xcc, 0xdd]);
        let mut assembler = H264RtpAssembler::new();

        // STAP-A with SPS, PPS and an IDR, followed by a separate SEI NAL.
        assert!(assembler
            .push_rtp_payload(10, false, &stap_a(&[sps.clone(), pps.clone(), idr.clone()]))
            .is_empty());
        assert!(assembler.push_rtp_payload(10, false, &sei).is_empty());
        let units = assembler.push_rtp_payload(10, true, &raw_nal(1, &[0x11]));
        assert_eq!(units.len(), 1);
        assert_eq!(units[0].timing.unwrap().capture_ms, stamp);
        assert_eq!(h264_annexb_nal_types(&units[0].annexb), vec![7, 8, 5, 6, 1]);

        // FU-A fragmented IDR; only the final fragment (with marker) flushes.
        let mut assembler = H264RtpAssembler::new();
        assert!(assembler.push_rtp_payload(20, false, &sei).is_empty());
        let start = vec![0x7c, 0x80 | 5, 0xaa, 0xbb];
        let middle = vec![0x7c, 5, 0xcc];
        let end = vec![0x7c, 0x40 | 5, 0xdd];
        assert!(assembler.push_rtp_payload(20, false, &start).is_empty());
        assert!(assembler.push_rtp_payload(20, false, &middle).is_empty());
        let units = assembler.push_rtp_payload(20, true, &end);
        assert_eq!(units.len(), 1);
        assert_eq!(units[0].timing.unwrap().capture_ms, stamp);
        let nals = h264_annexb_nal_units(&units[0].annexb);
        assert_eq!(nals.len(), 2);
        assert_eq!(nals[0], sei.as_slice());
        assert_eq!(nals[1], &[0x65, 0xaa, 0xbb, 0xcc, 0xdd]);
    }

    #[test]
    fn test_h264_assembler_timestamp_switch_and_oversize_drop() {
        let stamp = 1_797_000_000_200;
        let sei = encode_stime_nal(stamp, 1);
        let mut assembler = H264RtpAssembler::new();
        let _ = assembler.push_rtp_payload(100, false, &sei);
        // A new timestamp flushes the old unit even without a marker bit.
        let units = assembler.push_rtp_payload(101, true, &raw_nal(5, &[1, 2, 3]));
        assert_eq!(units.len(), 2);
        assert_eq!(units[0].timing.unwrap().capture_ms, stamp);
        assert!(units[1].timing.is_none());

        // Oversized NALs drop the whole access unit; the next boundary resets.
        let mut small = H264RtpAssembler::with_limits(8, 4);
        assert!(small
            .push_rtp_payload(1, true, &raw_nal(5, &[1, 2, 3, 4, 5]))
            .is_empty());
        let units = small.push_rtp_payload(2, true, &raw_nal(1, &[9]));
        assert_eq!(units.len(), 1);
        assert_eq!(h264_annexb_nal_types(&units[0].annexb), vec![1]);
        assert!(h264_annexb_nal_types(&[]).is_empty());
        assert_eq!(
            h264_annexb_nal_units(&[0x65, 1, 2]),
            vec![&[0x65, 1, 2][..]]
        );
    }
}
