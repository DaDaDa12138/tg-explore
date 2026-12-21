//! Shared golden vectors for the Python reference and Rust core.
//!
//! The vectors live under `backend/tests/fixtures/manifest_contract/` and are
//! also executed by `backend/tests/test_library_restore_contract_062.py`.
//! Keeping one fixture for both implementations prevents a silent semantic
//! drift between the Python reference and the native wheel.

use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs;
use tgcopy_manifest_core::{validate_envelope, EnvelopeExpected, Limits, Verification};

fn decode_hex(text: &str) -> Vec<u8> {
    assert!(text.len() % 2 == 0, "raw_hex must have an even length");
    (0..text.len())
        .step_by(2)
        .map(|index| u8::from_str_radix(&text[index..index + 2], 16).expect("valid hex"))
        .collect()
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut output = String::with_capacity(digest.len() * 2);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut output, "{byte:02x}");
    }
    output
}

fn lookup<'a>(value: &'a Value, path: &str) -> Option<&'a Value> {
    path.split('.')
        .try_fold(value, |current, key| current.get(key))
}

fn expected_from(value: &Value) -> EnvelopeExpected {
    EnvelopeExpected {
        library_id: value["library_id"].as_i64().expect("library_id"),
        job_id: value["job_id"].as_i64().expect("job_id"),
        generation: value["generation"].as_i64().expect("generation"),
        manifest_uuid: value["manifest_uuid"]
            .as_str()
            .expect("manifest_uuid")
            .to_owned(),
        created_at: value["created_at"].as_str().map(str::to_owned),
        account_id: value["account_id"].as_i64().expect("account_id"),
        channel_id: value["channel_id"].as_i64().expect("channel_id"),
        size: value["size"].as_i64().expect("size"),
        sha256: value["sha256"].as_str().expect("sha256").to_owned(),
    }
}

fn verification_json(verification: &Verification) -> Value {
    serde_json::to_value(verification).expect("verification serializes")
}

#[test]
fn rust_core_matches_shared_golden_vectors() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../backend/tests/fixtures/manifest_contract/vectors.json"
    );
    let text = fs::read_to_string(path).expect("read shared vectors");
    let fixture: Value = serde_json::from_str(&text).expect("parse shared vectors");
    let vectors = fixture["vectors"].as_array().expect("vectors array");
    assert!(!vectors.is_empty());

    let default_limits = &fixture["default_limits"];
    for vector in vectors {
        let name = vector["name"].as_str().expect("vector name");
        let raw = decode_hex(vector["raw_hex"].as_str().expect("raw_hex"));
        let expected_value = &vector["expected"];
        let expected = expected_from(expected_value);
        let mut limits = Limits {
            max_bytes: default_limits["max_bytes"].as_u64().unwrap() as usize,
            max_files: default_limits["max_files"].as_u64().unwrap() as usize,
            max_parts: default_limits["max_parts"].as_u64().unwrap() as usize,
        };
        if let Some(override_limits) = vector.get("limits") {
            if let Some(value) = override_limits.get("max_bytes") {
                limits.max_bytes = value.as_u64().unwrap() as usize;
            }
            if let Some(value) = override_limits.get("max_files") {
                limits.max_files = value.as_u64().unwrap() as usize;
            }
            if let Some(value) = override_limits.get("max_parts") {
                limits.max_parts = value.as_u64().unwrap() as usize;
            }
        }

        let result = validate_envelope(&raw, &expected, &limits);
        let (status, code, verification, data) = match result {
            Ok(validated) => (
                200u64,
                "ok",
                validated.verification,
                Some(validated.data.to_json()),
            ),
            Err(error) => (
                u64::from(error.status_code),
                error.code,
                error.verification,
                None,
            ),
        };
        assert_eq!(status, vector["status"].as_u64().unwrap(), "{name}: status");
        assert_eq!(code, vector["code"].as_str().unwrap(), "{name}: code");

        let verification_json = verification_json(&verification);
        if let Some(checks) = vector.get("checks").and_then(Value::as_object) {
            for (key, wanted) in checks {
                assert_eq!(
                    lookup(&verification_json, key),
                    Some(wanted),
                    "{name}: check {key}"
                );
            }
        }

        if status == 200 {
            let data = data.expect("successful validation has data");
            assert_eq!(
                data["library_id"], expected_value["library_id"],
                "{name}: data library_id"
            );
            assert_eq!(
                data["manifest_uuid"], expected_value["manifest_uuid"],
                "{name}: data manifest_uuid"
            );
        } else if let Some(forbidden) = vector
            .get("forbidden_message_substrings")
            .and_then(Value::as_array)
        {
            // `error.message` is not retained above; re-run to inspect it.
            let error = validate_envelope(&raw, &expected, &limits).expect_err("expected error");
            for needle in forbidden {
                let needle = needle.as_str().expect("forbidden string");
                assert!(
                    !error.message.contains(needle),
                    "{name}: message leaked {needle}"
                );
            }
        }

        if status == 200 {
            assert_eq!(
                verification_json["computed_sha256"],
                Value::String(sha256_hex(&raw)),
                "{name}: recomputed digest"
            );
        }
    }
}

#[test]
fn rust_core_rejects_overflowing_timestamp_offsets_without_panicking() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../backend/tests/fixtures/manifest_contract/vectors.json"
    );
    let fixture: Value =
        serde_json::from_str(&fs::read_to_string(path).expect("read vectors")).expect("parse");
    let base = &fixture["vectors"][0];
    let raw = decode_hex(base["raw_hex"].as_str().unwrap());
    let expected = expected_from(&base["expected"]);
    let limits = Limits {
        max_bytes: 8 * 1024 * 1024,
        max_files: 10_000,
        max_parts: 50_000,
    };
    let text = String::from_utf8(raw.clone()).unwrap();
    for bad in ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"] {
        let candidate = text
            .replace(
                "\"created_at\":\"2026-12-21T01:02:03Z\"",
                &format!("\"created_at\":\"{bad}\""),
            )
            .into_bytes();
        let candidate_expected = EnvelopeExpected {
            size: candidate.len() as i64,
            sha256: sha256_hex(&candidate),
            ..expected.clone()
        };
        let error = validate_envelope(&candidate, &candidate_expected, &limits)
            .expect_err("overflowing timestamp offset must be rejected");
        assert_eq!(error.status_code, 422);
        assert_eq!(error.code, "invalid_identity");
    }
}
