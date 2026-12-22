//! Pure Rust implementation of the restore-manifest envelope contract.
//!
//! The crate has no filesystem, database, Telegram or Python dependency.  It
//! parses strict UTF-8 JSON bytes, verifies byte identity and scope, enforces
//! bounded envelope limits and returns structured verification evidence.  The
//! Python reference in ``backend/app/library/manifest_contract.py`` and this
//! crate must agree on every golden vector.

#![allow(clippy::result_large_err)]

use serde::de::{self, DeserializeSeed, Deserializer, MapAccess, SeqAccess, Visitor};
use serde::Serialize;
use serde_json::{Number, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fmt;

pub const MAX_JSON_DEPTH: usize = 64;
pub const MAX_INT: i64 = i64::MAX;
pub const CONTRACT_VERSION: u32 = 1;
pub const MANIFEST_FORMAT: &str = "tgcopy-library-manifest/1";

const REQUIRED_TOP_LEVEL: [&str; 7] = [
    "format",
    "library_id",
    "job_id",
    "manifest_uuid",
    "generation",
    "created_at",
    "files",
];
const KNOWN_TOP_LEVEL: [&str; 11] = [
    "format",
    "library_id",
    "job_id",
    "manifest_uuid",
    "generation",
    "created_at",
    "files",
    "library_name",
    "account_id",
    "channel_id",
    "source_hash",
];

#[derive(Debug, Clone, PartialEq)]
pub enum StrictValue {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
    Array(Vec<StrictValue>),
    Object(BTreeMap<String, StrictValue>),
}

impl StrictValue {
    pub fn as_object(&self) -> Option<&BTreeMap<String, StrictValue>> {
        match self {
            StrictValue::Object(map) => Some(map),
            _ => None,
        }
    }

    pub fn as_array(&self) -> Option<&Vec<StrictValue>> {
        match self {
            StrictValue::Array(items) => Some(items),
            _ => None,
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            StrictValue::Str(value) => Some(value),
            _ => None,
        }
    }

    pub fn as_bool(&self) -> Option<bool> {
        match self {
            StrictValue::Bool(value) => Some(*value),
            _ => None,
        }
    }

    pub fn as_i64(&self) -> Option<i64> {
        match self {
            StrictValue::Int(value) => Some(*value),
            _ => None,
        }
    }

    pub fn to_json(&self) -> Value {
        match self {
            StrictValue::Null => Value::Null,
            StrictValue::Bool(value) => Value::Bool(*value),
            StrictValue::Int(value) => Value::Number(Number::from(*value)),
            StrictValue::Float(value) => Number::from_f64(*value)
                .map(Value::Number)
                .unwrap_or(Value::Null),
            StrictValue::Str(value) => Value::String(value.clone()),
            StrictValue::Array(items) => {
                Value::Array(items.iter().map(StrictValue::to_json).collect())
            }
            StrictValue::Object(map) => {
                let mut object = serde_json::Map::with_capacity(map.len());
                for (key, value) in map {
                    object.insert(key.clone(), value.to_json());
                }
                Value::Object(object)
            }
        }
    }
}

struct StrictSeed {
    depth: usize,
}

impl<'de> DeserializeSeed<'de> for StrictSeed {
    type Value = StrictValue;

    fn deserialize<D>(self, deserializer: D) -> Result<Self::Value, D::Error>
    where
        D: Deserializer<'de>,
    {
        deserializer.deserialize_any(StrictVisitor { depth: self.depth })
    }
}

struct StrictVisitor {
    depth: usize,
}

impl<'de> Visitor<'de> for StrictVisitor {
    type Value = StrictValue;

    fn expecting(&self, formatter: &mut fmt::Formatter) -> fmt::Result {
        formatter.write_str("a strict JSON value")
    }

    fn visit_bool<E>(self, value: bool) -> Result<Self::Value, E> {
        Ok(StrictValue::Bool(value))
    }

    fn visit_i64<E>(self, value: i64) -> Result<Self::Value, E> {
        Ok(StrictValue::Int(value))
    }

    fn visit_u64<E>(self, value: u64) -> Result<Self::Value, E>
    where
        E: de::Error,
    {
        if value > MAX_INT as u64 {
            return Err(E::custom("integer is outside the signed 64-bit range"));
        }
        Ok(StrictValue::Int(value as i64))
    }

    fn visit_f64<E>(self, value: f64) -> Result<Self::Value, E>
    where
        E: de::Error,
    {
        if !value.is_finite() {
            return Err(E::custom("non-finite JSON number"));
        }
        Ok(StrictValue::Float(value))
    }

    fn visit_str<E>(self, value: &str) -> Result<Self::Value, E> {
        Ok(StrictValue::Str(value.to_owned()))
    }

    fn visit_string<E>(self, value: String) -> Result<Self::Value, E> {
        Ok(StrictValue::Str(value))
    }

    fn visit_unit<E>(self) -> Result<Self::Value, E> {
        Ok(StrictValue::Null)
    }

    fn visit_none<E>(self) -> Result<Self::Value, E> {
        Ok(StrictValue::Null)
    }

    fn visit_seq<A>(self, mut sequence: A) -> Result<Self::Value, A::Error>
    where
        A: SeqAccess<'de>,
    {
        if self.depth >= MAX_JSON_DEPTH {
            return Err(de::Error::custom("JSON nesting is too deep"));
        }
        let mut items = Vec::new();
        while let Some(item) = sequence.next_element_seed(StrictSeed {
            depth: self.depth + 1,
        })? {
            items.push(item);
        }
        Ok(StrictValue::Array(items))
    }

    fn visit_map<A>(self, mut map: A) -> Result<Self::Value, A::Error>
    where
        A: MapAccess<'de>,
    {
        if self.depth >= MAX_JSON_DEPTH {
            return Err(de::Error::custom("JSON nesting is too deep"));
        }
        let mut object = BTreeMap::new();
        while let Some(key) = map.next_key::<String>()? {
            if object.contains_key(&key) {
                return Err(de::Error::custom("duplicate JSON key"));
            }
            let value = map.next_value_seed(StrictSeed {
                depth: self.depth + 1,
            })?;
            object.insert(key, value);
        }
        Ok(StrictValue::Object(object))
    }
}

fn reject_overflowing_integer_tokens(text: &str) -> Result<(), String> {
    // serde_json converts integer tokens beyond u64::MAX into f64, while the
    // Python reference rejects every integer token outside i64.  Scan tokens
    // outside strings first so both implementations agree on the contract.
    let bytes = text.as_bytes();
    let mut index = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    while index < bytes.len() {
        let byte = bytes[index];
        if in_string {
            if escaped {
                escaped = false;
            } else if byte == b'\\' {
                escaped = true;
            } else if byte == b'"' {
                in_string = false;
            }
            index += 1;
            continue;
        }
        if byte == b'"' {
            in_string = true;
            index += 1;
            continue;
        }
        if byte == b'-' || byte.is_ascii_digit() {
            let start = index;
            if bytes[index] == b'-' {
                index += 1;
            }
            let digits_start = index;
            while index < bytes.len() && bytes[index].is_ascii_digit() {
                index += 1;
            }
            if index == digits_start {
                index = start + 1;
                continue;
            }
            let mut is_float = false;
            if index < bytes.len() && bytes[index] == b'.' {
                is_float = true;
                index += 1;
                while index < bytes.len() && bytes[index].is_ascii_digit() {
                    index += 1;
                }
            }
            if index < bytes.len() && (bytes[index] == b'e' || bytes[index] == b'E') {
                is_float = true;
                index += 1;
                if index < bytes.len() && (bytes[index] == b'+' || bytes[index] == b'-') {
                    index += 1;
                }
                while index < bytes.len() && bytes[index].is_ascii_digit() {
                    index += 1;
                }
            }
            if !is_float && text[start..index].parse::<i64>().is_err() {
                return Err("integer is outside the signed 64-bit range".to_owned());
            }
            continue;
        }
        index += 1;
    }
    Ok(())
}

fn normalize_negative_zero_integer_tokens(text: &str) -> String {
    // serde_json parses ``-0`` as a float, while Python's json module keeps it
    // as the integer zero.  Normalize only the exact integer token outside
    // strings so both contract implementations agree; ``-0.0`` and ``-0e1``
    // remain floats.
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut index = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    while index < bytes.len() {
        let byte = bytes[index];
        if in_string {
            out.push(byte);
            if escaped {
                escaped = false;
            } else if byte == b'\\' {
                escaped = true;
            } else if byte == b'"' {
                in_string = false;
            }
            index += 1;
            continue;
        }
        if byte == b'"' {
            in_string = true;
            out.push(byte);
            index += 1;
            continue;
        }
        if byte == b'-' && bytes.get(index + 1) == Some(&b'0') {
            let after = bytes.get(index + 2).copied();
            let continues_number = matches!(after, Some(b'0'..=b'9' | b'.' | b'e' | b'E'));
            if !continues_number {
                out.push(b'0');
                index += 2;
                continue;
            }
        }
        out.push(byte);
        index += 1;
    }
    String::from_utf8(out).expect("input was valid UTF-8")
}

pub fn parse_strict_json(text: &str) -> Result<StrictValue, String> {
    reject_overflowing_integer_tokens(text)?;
    let normalized = normalize_negative_zero_integer_tokens(text);
    let mut deserializer = serde_json::Deserializer::from_str(&normalized);
    let value = StrictSeed { depth: 0 }
        .deserialize(&mut deserializer)
        .map_err(|error| error.to_string())?;
    deserializer.end().map_err(|error| error.to_string())?;
    Ok(value)
}

fn parse_digits(bytes: &[u8], start: usize, length: usize) -> Option<i64> {
    let mut value = 0i64;
    for byte in bytes.get(start..start + length)? {
        if !byte.is_ascii_digit() {
            return None;
        }
        value = value * 10 + i64::from(*byte - b'0');
    }
    Some(value)
}

fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn days_in_month(year: i64, month: i64) -> i64 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap_year(year) => 29,
        2 => 28,
        _ => 0,
    }
}

fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = if year >= 0 { year } else { year - 399 } / 400;
    let year_of_era = year - era * 400;
    let day_of_year = (153 * (month + if month > 2 { -3 } else { 9 }) + 2) / 5 + day - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

/// Parse the contract timestamp into microseconds since the Unix epoch.
///
/// Accepted forms are ``YYYY-MM-DD[T ]HH:MM:SS`` with optional 1..6 fractional
/// digits and a required ``Z`` or ``+HH:MM``/``-HH:MM`` offset.  Leap seconds
/// and offset hours beyond 23 are rejected.  UTC conversion is checked for
/// overflow so years 0001/9999 at the extreme offsets fail cleanly.
pub fn parse_timestamp(value: &str) -> Option<i64> {
    if value.len() > 64 {
        return None;
    }
    let value = value.trim();
    if value.is_empty() {
        return None;
    }
    let bytes = value.as_bytes();
    if bytes.len() < 20 {
        return None;
    }
    if bytes[4] != b'-' || bytes[7] != b'-' {
        return None;
    }
    let year = parse_digits(bytes, 0, 4)?;
    let month = parse_digits(bytes, 5, 2)?;
    let day = parse_digits(bytes, 8, 2)?;
    if bytes[10] != b'T' && bytes[10] != b' ' {
        return None;
    }
    if bytes[13] != b':' || bytes[16] != b':' {
        return None;
    }
    let hour = parse_digits(bytes, 11, 2)?;
    let minute = parse_digits(bytes, 14, 2)?;
    let second = parse_digits(bytes, 17, 2)?;
    let mut index = 19;
    let mut micros = 0i64;
    if index < bytes.len() && bytes[index] == b'.' {
        index += 1;
        let start = index;
        while index < bytes.len() && bytes[index].is_ascii_digit() {
            index += 1;
        }
        let digits = index - start;
        if digits == 0 || digits > 6 {
            return None;
        }
        let fraction = parse_digits(bytes, start, digits)?;
        micros = fraction * 10i64.pow((6 - digits) as u32);
    }
    if index >= bytes.len() {
        return None;
    }
    let offset_seconds: i64 = match bytes[index] {
        b'Z' | b'z' => {
            index += 1;
            0
        }
        b'+' | b'-' => {
            let sign = if bytes[index] == b'-' { -1 } else { 1 };
            index += 1;
            if index + 5 > bytes.len() || bytes[index + 2] != b':' {
                return None;
            }
            let offset_hour = parse_digits(bytes, index, 2)?;
            let offset_minute = parse_digits(bytes, index + 3, 2)?;
            if offset_hour > 23 || offset_minute > 59 {
                return None;
            }
            index += 5;
            sign * (offset_hour * 3600 + offset_minute * 60)
        }
        _ => return None,
    };
    if index != bytes.len() {
        return None;
    }
    if !(1..=9999).contains(&year) || !(1..=12).contains(&month) {
        return None;
    }
    if !(1..=days_in_month(year, month)).contains(&day) {
        return None;
    }
    if hour > 23 || minute > 59 || second > 59 {
        return None;
    }
    let days = days_from_civil(year, month, day);
    let seconds = days
        .checked_mul(86_400)?
        .checked_add(hour * 3600 + minute * 60 + second)?
        .checked_sub(offset_seconds)?;
    let min_seconds = days_from_civil(1, 1, 1).checked_mul(86_400)?;
    let max_seconds = days_from_civil(9999, 12, 31)
        .checked_mul(86_400)?
        .checked_add(23 * 3600 + 59 * 60 + 59)?;
    if seconds < min_seconds || seconds > max_seconds {
        return None;
    }
    seconds.checked_mul(1_000_000)?.checked_add(micros)
}

pub fn normalize_uuid(value: &str) -> Option<String> {
    let text = value.trim();
    if text.len() == 32 && text.chars().all(|ch| ch.is_ascii_hexdigit()) {
        return Some(text.to_ascii_lowercase());
    }
    if text.len() == 36 {
        let bytes = text.as_bytes();
        if bytes[8] == b'-' && bytes[13] == b'-' && bytes[18] == b'-' && bytes[23] == b'-' {
            let mut normalized = String::with_capacity(32);
            for (index, ch) in text.chars().enumerate() {
                if matches!(index, 8 | 13 | 18 | 23) {
                    continue;
                }
                if !ch.is_ascii_hexdigit() {
                    return None;
                }
                normalized.push(ch.to_ascii_lowercase());
            }
            return Some(normalized);
        }
    }
    None
}

fn is_sha256_hex(value: &str) -> bool {
    let value = value.trim();
    value.len() == 64 && value.chars().all(|ch| ch.is_ascii_hexdigit())
}

fn hex(bytes: &[u8]) -> String {
    let mut output = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        use std::fmt::Write as _;
        let _ = write!(&mut output, "{byte:02x}");
    }
    output
}

#[derive(Debug, Clone)]
pub struct EnvelopeExpected {
    pub library_id: i64,
    pub job_id: i64,
    pub generation: i64,
    pub manifest_uuid: String,
    pub created_at: Option<String>,
    pub account_id: i64,
    pub channel_id: i64,
    pub size: i64,
    pub sha256: String,
}

#[derive(Debug, Clone, Copy)]
pub struct Limits {
    pub max_bytes: usize,
    pub max_files: usize,
    pub max_parts: usize,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct ScopeEvidence {
    pub library_id: String,
    pub job_id: String,
    pub manifest_uuid: String,
    pub generation: String,
    pub created_at: String,
    pub account_id: String,
    pub channel_id: String,
}

impl Default for ScopeEvidence {
    fn default() -> Self {
        Self {
            library_id: "unverified".to_owned(),
            job_id: "unverified".to_owned(),
            manifest_uuid: "unverified".to_owned(),
            generation: "unverified".to_owned(),
            created_at: "unverified".to_owned(),
            account_id: "unverified".to_owned(),
            channel_id: "unverified".to_owned(),
        }
    }
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct Scope {
    pub library_id: i64,
    pub account_id: i64,
    pub channel_id: i64,
    pub job_library_id: i64,
    pub evidence: ScopeEvidence,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct Verification {
    pub checksum: String,
    pub hash_state: String,
    pub bytes_verified: bool,
    pub size_ok: bool,
    pub sha256_ok: bool,
    pub computed_size: Option<usize>,
    pub recorded_size: i64,
    pub computed_sha256: Option<String>,
    pub recorded_sha256: String,
    pub encoding: String,
    pub format: Option<String>,
    pub manifest_uuid: Option<String>,
    pub manifest_generation: Option<i64>,
    pub manifest_library_id: Option<i64>,
    pub manifest_job_id: Option<i64>,
    pub scope: Scope,
    pub scope_ok: bool,
    pub raw_entries: usize,
    pub raw_parts: usize,
    pub parsed_files: usize,
    pub tombstones: usize,
    pub duplicate_entries: usize,
    pub invalid_entries: usize,
    pub parser_errors_total: usize,
    pub counts_consistent: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub scope_errors: Option<Vec<String>>,
}

#[derive(Debug, Clone)]
pub struct ContractError {
    pub status_code: u16,
    pub code: &'static str,
    pub message: String,
    pub verification: Verification,
}

impl ContractError {
    fn new(
        status_code: u16,
        code: &'static str,
        message: impl Into<String>,
        verification: Verification,
    ) -> Self {
        Self {
            status_code,
            code,
            message: message.into(),
            verification,
        }
    }
}

#[derive(Debug, Clone)]
pub struct ValidatedEnvelope {
    pub verification: Verification,
    pub data: StrictValue,
}

pub fn base_verification(raw: Option<&[u8]>, expected: &EnvelopeExpected) -> Verification {
    let (computed_size, computed_sha256, size_ok, sha256_ok, checksum, hash_state) = match raw {
        None => (None, None, false, false, "not_computed", "not_computed"),
        Some(bytes) => {
            let digest = hex(&Sha256::digest(bytes));
            let size = bytes.len();
            let size_ok = size as i64 == expected.size;
            let sha256_ok = digest == expected.sha256.to_lowercase();
            (
                Some(size),
                Some(digest),
                size_ok,
                sha256_ok,
                "failed",
                "failed",
            )
        }
    };
    Verification {
        checksum: checksum.to_owned(),
        hash_state: hash_state.to_owned(),
        bytes_verified: false,
        size_ok,
        sha256_ok,
        computed_size,
        recorded_size: expected.size,
        computed_sha256,
        recorded_sha256: expected.sha256.clone(),
        encoding: "utf-8".to_owned(),
        format: None,
        manifest_uuid: None,
        manifest_generation: None,
        manifest_library_id: None,
        manifest_job_id: None,
        scope: Scope {
            library_id: expected.library_id,
            account_id: expected.account_id,
            channel_id: expected.channel_id,
            job_library_id: expected.library_id,
            evidence: ScopeEvidence::default(),
        },
        scope_ok: false,
        raw_entries: 0,
        raw_parts: 0,
        parsed_files: 0,
        tombstones: 0,
        duplicate_entries: 0,
        invalid_entries: 0,
        parser_errors_total: 0,
        counts_consistent: false,
        scope_errors: None,
    }
}

fn strict_int(value: Option<&StrictValue>, name: &str, minimum: i64) -> Result<i64, String> {
    match value {
        Some(StrictValue::Int(number)) if *number >= minimum => Ok(*number),
        _ => Err(format!("{name} must be an integer")),
    }
}

fn invalid_entry(index: usize, message: &str, verification: &Verification) -> ContractError {
    ContractError::new(
        422,
        "invalid_manifest_entry",
        format!("Manifest 文件条目 #{index} 字段类型无效：{message}。"),
        verification.clone(),
    )
}

fn invalid_part(index: usize, message: &str, verification: &Verification) -> ContractError {
    ContractError::new(
        422,
        "invalid_manifest_entry",
        format!("Manifest 分片 #{index} 字段类型无效：{message}。"),
        verification.clone(),
    )
}

fn validate_part_shape(
    part: &StrictValue,
    index: usize,
    verification: &Verification,
) -> Result<(), ContractError> {
    let object = match part {
        StrictValue::Object(object) => object,
        _ => return Err(invalid_part(index, "分片必须是对象", verification)),
    };
    for (field, minimum) in [("idx", 0), ("offset", 0), ("length", 1), ("message_id", 1)] {
        let value = object
            .get(field)
            .ok_or_else(|| invalid_part(index, &format!("缺少 {field}"), verification))?;
        strict_int(Some(value), field, minimum)
            .map_err(|message| invalid_part(index, &message, verification))?;
    }
    for field in [
        "channel_id",
        "document_id",
        "document_dc_id",
        "document_size",
        "remote_account_id",
    ] {
        if let Some(value) = object.get(field) {
            if matches!(value, StrictValue::Null) {
                continue;
            }
            strict_int(Some(value), field, 0)
                .map_err(|message| invalid_part(index, &message, verification))?;
        }
    }
    Ok(())
}

fn validate_optional_file_fields<'a>(
    object: &'a BTreeMap<String, StrictValue>,
    index: usize,
    verification: &Verification,
) -> Result<Option<&'a Vec<StrictValue>>, ContractError> {
    if let Some(value) = object.get("size") {
        strict_int(Some(value), "size", 1)
            .map_err(|message| invalid_entry(index, &message, verification))?;
    }
    if let Some(value) = object.get("sha256") {
        if !matches!(value, StrictValue::Str(_)) {
            return Err(invalid_entry(index, "sha256 必须是字符串", verification));
        }
    }
    for field in ["mime", "hash_provenance"] {
        if let Some(value) = object.get(field) {
            if !matches!(value, StrictValue::Str(_)) {
                return Err(invalid_entry(
                    index,
                    &format!("{field} 必须是字符串"),
                    verification,
                ));
            }
        }
    }
    if let Some(value) = object.get("generation") {
        strict_int(Some(value), "generation", 0)
            .map_err(|message| invalid_entry(index, &message, verification))?;
    }
    for field in ["version_uuid", "parent_version_uuid"] {
        if let Some(value) = object.get(field) {
            match value.as_str() {
                Some(text) => {
                    if !text.is_empty() && normalize_uuid(text).is_none() {
                        return Err(invalid_entry(
                            index,
                            &format!("{field} 不是合法 UUID"),
                            verification,
                        ));
                    }
                }
                None => {
                    return Err(invalid_entry(
                        index,
                        &format!("{field} 必须是字符串"),
                        verification,
                    ))
                }
            }
        }
    }
    let mut parts: Option<&Vec<StrictValue>> = None;
    if let Some(value) = object.get("parts") {
        match value {
            StrictValue::Array(items) => parts = Some(items),
            _ => return Err(invalid_entry(index, "parts 必须是列表", verification)),
        }
    }
    let mut part_count: Option<i64> = None;
    if let Some(value) = object.get("part_count") {
        let count = strict_int(Some(value), "part_count", 0)
            .map_err(|message| invalid_entry(index, &message, verification))?;
        part_count = Some(count);
        if let Some(items) = parts {
            if count != items.len() as i64 {
                return Err(invalid_entry(
                    index,
                    "part_count 必须等于 parts 的实际数量",
                    verification,
                ));
            }
        } else if count != 0 {
            return Err(invalid_entry(
                index,
                "part_count 必须等于 parts 的实际数量",
                verification,
            ));
        }
    }
    let _ = part_count;
    if let Some(items) = parts {
        for (part_index, part) in items.iter().enumerate() {
            validate_part_shape(part, part_index, verification)?;
        }
    }
    Ok(parts)
}

fn validate_file_shape(
    entry: &StrictValue,
    index: usize,
    verification: &Verification,
) -> Result<(), ContractError> {
    let object = match entry {
        StrictValue::Object(object) => object,
        _ => return Err(invalid_entry(index, "条目必须是对象", verification)),
    };
    let rel_path = object.get("rel_path").and_then(StrictValue::as_str);
    match rel_path {
        Some(text) if !text.is_empty() && text.chars().count() <= 1024 => {}
        _ => {
            return Err(invalid_entry(
                index,
                "rel_path 必须是 1..1024 字符的字符串",
                verification,
            ))
        }
    }
    let tombstone = match object.get("tombstone") {
        None => false,
        Some(StrictValue::Bool(value)) => *value,
        Some(_) => return Err(invalid_entry(index, "tombstone 必须是布尔值", verification)),
    };
    let parts = validate_optional_file_fields(object, index, verification)?;
    if tombstone {
        return Ok(());
    }
    if !object.contains_key("size") {
        return Err(invalid_entry(index, "缺少 size", verification));
    }
    if parts.is_none() {
        return Err(invalid_entry(index, "缺少 parts 列表", verification));
    }
    Ok(())
}

fn evidence_accepted(value: &str) -> bool {
    matches!(value, "manifest+db" | "manifest+record" | "db_relation")
}

pub fn validate_envelope(
    raw: &[u8],
    expected: &EnvelopeExpected,
    limits: &Limits,
) -> Result<ValidatedEnvelope, ContractError> {
    if raw.len() > limits.max_bytes {
        return Err(ContractError::new(
            413,
            "manifest_too_large",
            format!(
                "原始 Manifest 超过 {} MiB 上限。",
                limits.max_bytes / (1024 * 1024)
            ),
            base_verification(None, expected),
        ));
    }
    let mut verification = base_verification(Some(raw), expected);
    if !verification.size_ok || !verification.sha256_ok {
        let mut parts = Vec::new();
        if !verification.size_ok {
            parts.push(format!(
                "大小记录 {} B，实际 {} B",
                expected.size,
                verification.computed_size.unwrap_or(0)
            ));
        }
        if !verification.sha256_ok {
            parts.push("SHA-256 不一致".to_owned());
        }
        return Err(ContractError::new(
            422,
            "material_corrupt",
            format!("原始 Manifest 字节与记录不一致：{}。", parts.join("；")),
            verification,
        ));
    }
    verification.checksum = "verified".to_owned();
    verification.bytes_verified = true;
    verification.hash_state = "verified".to_owned();
    let text = match std::str::from_utf8(raw) {
        Ok(text) => text,
        Err(_) => {
            return Err(ContractError::new(
                422,
                "invalid_utf8",
                "Manifest 原文不是有效的 UTF-8。",
                verification,
            ))
        }
    };
    let data = match parse_strict_json(text) {
        Ok(data) => data,
        Err(_) => {
            return Err(ContractError::new(
                422,
                "invalid_json",
                "Manifest 原文不是严格有效 JSON。",
                verification,
            ))
        }
    };
    let object = match &data {
        StrictValue::Object(object) => object,
        _ => {
            return Err(ContractError::new(
                422,
                "invalid_manifest",
                "Manifest 顶层必须是 JSON 对象。",
                verification,
            ))
        }
    };
    if object
        .keys()
        .any(|key| !KNOWN_TOP_LEVEL.contains(&key.as_str()))
    {
        return Err(ContractError::new(
            422,
            "invalid_manifest",
            "Manifest 包含未声明的顶层字段。",
            verification,
        ));
    }
    if object.get("format").and_then(StrictValue::as_str) != Some(MANIFEST_FORMAT) {
        return Err(ContractError::new(
            422,
            "invalid_format",
            "Manifest format 不受支持。",
            verification,
        ));
    }
    for required in REQUIRED_TOP_LEVEL {
        if !object.contains_key(required) {
            return Err(ContractError::new(
                422,
                "invalid_identity",
                format!("Manifest 缺少必需字段 {required}。"),
                verification,
            ));
        }
    }
    let identity_error = |message: String, evidence: &Verification| {
        ContractError::new(
            422,
            "invalid_identity",
            format!("Manifest 身份字段无效：{message}。"),
            evidence.clone(),
        )
    };
    let manifest_library_id = strict_int(object.get("library_id"), "library_id", 1)
        .map_err(|message| identity_error(message, &verification))?;
    let manifest_job_id = strict_int(object.get("job_id"), "job_id", 1)
        .map_err(|message| identity_error(message, &verification))?;
    let manifest_generation = strict_int(object.get("generation"), "generation", 1)
        .map_err(|message| identity_error(message, &verification))?;
    let manifest_uuid_text = object.get("manifest_uuid").and_then(StrictValue::as_str);
    let manifest_uuid = manifest_uuid_text.and_then(normalize_uuid);
    if manifest_uuid.is_none() {
        return Err(ContractError::new(
            422,
            "invalid_identity",
            "Manifest 的 manifest_uuid 不是合法 UUID。",
            verification,
        ));
    }
    let manifest_created = object
        .get("created_at")
        .and_then(StrictValue::as_str)
        .and_then(parse_timestamp);
    if manifest_created.is_none() {
        return Err(ContractError::new(
            422,
            "invalid_identity",
            "Manifest 的 created_at 无效：created_at must be an ISO-8601 timestamp with offset。",
            verification,
        ));
    }
    verification.format = object
        .get("format")
        .and_then(StrictValue::as_str)
        .map(str::to_owned);
    verification.manifest_uuid = manifest_uuid_text.map(str::to_owned);
    verification.manifest_generation = Some(manifest_generation);
    verification.manifest_library_id = Some(manifest_library_id);
    verification.manifest_job_id = Some(manifest_job_id);

    let mut scope_errors: Vec<String> = Vec::new();
    let mut evidence = ScopeEvidence::default();
    if manifest_library_id != expected.library_id {
        scope_errors.push("Manifest 的 library_id 与所选媒体库不一致。".to_owned());
    } else {
        evidence.library_id = "manifest+db".to_owned();
    }
    if manifest_job_id != expected.job_id {
        scope_errors.push("Manifest 的 job_id 与所选任务不一致。".to_owned());
    } else {
        evidence.job_id = "manifest+db".to_owned();
    }
    let expected_uuid = normalize_uuid(&expected.manifest_uuid);
    if expected_uuid.is_none() {
        scope_errors.push("本地记录中的 manifest_uuid 不是合法 UUID。".to_owned());
    } else if manifest_uuid != expected_uuid {
        scope_errors.push("Manifest 的 manifest_uuid 与记录不一致。".to_owned());
    } else {
        evidence.manifest_uuid = "manifest+record".to_owned();
    }
    if manifest_generation != expected.generation {
        scope_errors.push("Manifest 的 generation 与记录不一致。".to_owned());
    } else {
        evidence.generation = "manifest+record".to_owned();
    }
    match &expected.created_at {
        None => evidence.created_at = "recorded_missing".to_owned(),
        Some(value) => match parse_timestamp(value) {
            None => {
                scope_errors.push("本地记录中的 created_at 无效。".to_owned());
                evidence.created_at = "recorded_missing".to_owned();
            }
            Some(expected_created) if Some(expected_created) != manifest_created => {
                scope_errors.push("Manifest 的 created_at 与记录不一致。".to_owned());
            }
            Some(_) => evidence.created_at = "manifest+record".to_owned(),
        },
    }

    verification.scope.evidence = evidence.clone();
    if let Some(value) = object.get("library_name") {
        if !matches!(value, StrictValue::Str(_)) {
            return Err(ContractError::new(
                422,
                "invalid_identity",
                "Manifest 的 library_name 必须是字符串。",
                verification,
            ));
        }
    }
    if let Some(value) = object.get("source_hash") {
        match value.as_str() {
            Some("") => {}
            Some(text) if is_sha256_hex(text) => {}
            _ => {
                return Err(ContractError::new(
                    422,
                    "invalid_identity",
                    "Manifest 的 source_hash 不是合法 SHA-256。",
                    verification,
                ))
            }
        }
    }

    let expected_account_ok = expected.account_id > 0;
    let expected_channel_ok = expected.channel_id > 0;
    if !expected_account_ok {
        scope_errors.push("本地媒体库缺少账号绑定。".to_owned());
    }
    if !expected_channel_ok {
        scope_errors.push("本地媒体库缺少频道绑定。".to_owned());
    }
    if let Some(value) = object.get("account_id") {
        let raw_account = strict_int(Some(value), "account_id", 1)
            .map_err(|message| identity_error(message, &verification))?;
        if !expected_account_ok {
            evidence.account_id = "recorded_missing".to_owned();
        } else if raw_account != expected.account_id {
            scope_errors.push("Manifest 的 account_id 与所选媒体库的账号不一致。".to_owned());
        } else {
            evidence.account_id = "manifest+db".to_owned();
        }
    } else {
        evidence.account_id = if expected_account_ok {
            "db_relation".to_owned()
        } else {
            "recorded_missing".to_owned()
        };
    }
    verification.scope.evidence = evidence.clone();
    if let Some(value) = object.get("channel_id") {
        let raw_channel = strict_int(Some(value), "channel_id", 1)
            .map_err(|message| identity_error(message, &verification))?;
        if !expected_channel_ok {
            evidence.channel_id = "recorded_missing".to_owned();
        } else if raw_channel != expected.channel_id {
            scope_errors.push("Manifest 的 channel_id 与所选媒体库的频道不一致。".to_owned());
        } else {
            evidence.channel_id = "manifest+db".to_owned();
        }
    } else {
        evidence.channel_id = if expected_channel_ok {
            "db_relation".to_owned()
        } else {
            "recorded_missing".to_owned()
        };
    }
    verification.scope.evidence = evidence.clone();
    if !scope_errors.is_empty() {
        verification.scope_errors = Some(scope_errors.clone());
        return Err(ContractError::new(
            422,
            "scope_mismatch",
            format!("Manifest 身份或范围校验失败：{}", scope_errors.join(" ")),
            verification,
        ));
    }
    verification.scope.evidence = evidence;
    let files = match object.get("files") {
        Some(StrictValue::Array(files)) => files,
        _ => {
            return Err(ContractError::new(
                422,
                "invalid_manifest",
                "Manifest 缺少 files 列表。",
                verification,
            ))
        }
    };
    if files.len() > limits.max_files {
        return Err(ContractError::new(
            422,
            "manifest_too_many_files",
            format!(
                "Manifest 包含 {} 条记录，超过 {} 条预演上限。",
                files.len(),
                limits.max_files
            ),
            verification,
        ));
    }
    let mut raw_parts = 0usize;
    for entry in files {
        if let StrictValue::Object(entry_object) = entry {
            if let Some(StrictValue::Array(parts)) = entry_object.get("parts") {
                raw_parts = raw_parts.saturating_add(parts.len());
            }
        }
    }
    if raw_parts > limits.max_parts {
        return Err(ContractError::new(
            422,
            "manifest_too_many_parts",
            format!(
                "Manifest 分片总数 {} 超过 {} 个预演上限。",
                raw_parts, limits.max_parts
            ),
            verification,
        ));
    }
    for (index, entry) in files.iter().enumerate() {
        validate_file_shape(entry, index, &verification)?;
    }
    let scope_ok = [
        &verification.scope.evidence.library_id,
        &verification.scope.evidence.job_id,
        &verification.scope.evidence.manifest_uuid,
        &verification.scope.evidence.generation,
        &verification.scope.evidence.created_at,
        &verification.scope.evidence.account_id,
        &verification.scope.evidence.channel_id,
    ]
    .into_iter()
    .all(|value| evidence_accepted(value));
    verification.scope_ok = scope_ok;
    verification.raw_entries = files.len();
    verification.raw_parts = raw_parts;
    Ok(ValidatedEnvelope { verification, data })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn expected() -> EnvelopeExpected {
        EnvelopeExpected {
            library_id: 4,
            job_id: 42,
            generation: 1,
            manifest_uuid: "11111111111141118111111111111111".to_owned(),
            created_at: Some("2026-01-02T03:04:05.000006Z".to_owned()),
            account_id: 2,
            channel_id: 9001,
            size: 1,
            sha256: "00".repeat(32),
        }
    }

    #[test]
    fn uuid_forms_normalize_to_same_hex() {
        assert_eq!(
            normalize_uuid("11111111-1111-4111-8111-111111111111").as_deref(),
            Some("11111111111141118111111111111111")
        );
        assert_eq!(
            normalize_uuid("11111111111141118111111111111111").as_deref(),
            Some("11111111111141118111111111111111")
        );
        assert!(normalize_uuid("not-a-uuid").is_none());
    }

    #[test]
    fn timestamp_rejects_overflow_and_accepts_offsets() {
        assert!(parse_timestamp("0001-01-01T00:00:00+01:00").is_none());
        assert!(parse_timestamp("9999-12-31T23:59:59-01:00").is_none());
        assert!(parse_timestamp("2026-01-02T03:04:05Z").is_some());
        assert_eq!(
            parse_timestamp("2026-01-02T04:04:05+01:00"),
            parse_timestamp("2026-01-02T03:04:05Z")
        );
    }

    #[test]
    fn strict_json_rejects_duplicate_keys_and_non_finite_numbers() {
        assert!(parse_strict_json(r#"{"a":1,"a":2}"#).is_err());
        assert!(parse_strict_json(r#"{"a":NaN}"#).is_err());
        assert!(parse_strict_json(r#"{"a":1e400}"#).is_err());
        assert!(parse_strict_json(r#"{"a":9223372036854775808}"#).is_err());
        assert!(parse_strict_json(r#"{"a":18446744073709551616}"#).is_err());
        assert!(parse_strict_json(r#"{"a":-9223372036854775809}"#).is_err());
        assert!(parse_strict_json(r#"{"a":"18446744073709551616"}"#).is_ok());
        assert!(parse_strict_json(r#"{"a":10.0}"#).is_ok());
        assert!(matches!(
            parse_strict_json(r#"{"a":-0}"#)
                .unwrap()
                .as_object()
                .unwrap()
                .get("a"),
            Some(StrictValue::Int(0))
        ));
        assert!(matches!(
            parse_strict_json(r#"{"a":-0.0}"#).unwrap().as_object().unwrap().get("a"),
            Some(StrictValue::Float(value)) if *value == 0.0
        ));
        assert!(matches!(
            parse_strict_json(r#"{"a":"-0"}"#).unwrap().as_object().unwrap().get("a"),
            Some(StrictValue::Str(value)) if value == "-0"
        ));
    }

    #[test]
    fn invalid_manifest_does_not_echo_path_or_unknown_key() {
        let raw = br#"{"format":"tgcopy-library-manifest/1","library_id":4,"job_id":42,"manifest_uuid":"11111111111141118111111111111111","generation":1,"created_at":"2026-01-02T03:04:05Z","files":[{"rel_path":"secret/private.mkv","tombstone":true,"size":"bad"}],"extra":"x"}"#;
        let mut exp = expected();
        exp.size = raw.len() as i64;
        exp.sha256 = hex(&Sha256::digest(raw));
        let error = validate_envelope(
            raw,
            &exp,
            &Limits {
                max_bytes: 8 * 1024 * 1024,
                max_files: 10_000,
                max_parts: 50_000,
            },
        )
        .unwrap_err();
        assert!(!error.message.contains("secret/private.mkv"));
        assert!(!error.message.contains("extra"));
    }
}
