//! Thin PyO3 binding for the pure Rust manifest core.

use pyo3::exceptions::{PyKeyError, PyRuntimeError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};
use std::panic::{catch_unwind, AssertUnwindSafe};
use tgcopy_manifest_core::{
    validate_envelope as validate_core, EnvelopeExpected, Limits, CONTRACT_VERSION,
};

fn required<T: for<'a, 'py> FromPyObject<'a, 'py>>(
    expected: &Bound<'_, PyDict>,
    key: &str,
) -> PyResult<T> {
    let value = expected
        .get_item(key)?
        .ok_or_else(|| PyKeyError::new_err(key.to_owned()))?;
    value.extract::<T>().map_err(Into::<PyErr>::into)
}

fn json_to_py(py: Python<'_>, value: &serde_json::Value) -> PyResult<Py<PyAny>> {
    match value {
        serde_json::Value::Null => Ok(py.None()),
        serde_json::Value::Bool(flag) => {
            Ok((*flag).into_pyobject(py)?.to_owned().into_any().unbind())
        }
        serde_json::Value::Number(number) => {
            if let Some(integer) = number.as_i64() {
                Ok(integer.into_pyobject(py)?.into_any().unbind())
            } else if let Some(float) = number.as_f64() {
                Ok(float.into_pyobject(py)?.into_any().unbind())
            } else {
                Err(PyRuntimeError::new_err("unsupported JSON number"))
            }
        }
        serde_json::Value::String(text) => Ok(PyString::new(py, text).into_any().unbind()),
        serde_json::Value::Array(items) => {
            let list = PyList::empty(py);
            for item in items {
                list.append(json_to_py(py, item)?)?;
            }
            Ok(list.into_any().unbind())
        }
        serde_json::Value::Object(map) => {
            let dict = PyDict::new(py);
            for (key, item) in map {
                dict.set_item(key, json_to_py(py, item)?)?;
            }
            Ok(dict.into_any().unbind())
        }
    }
}

#[pyfunction]
#[pyo3(signature = (raw, expected, *, max_bytes, max_files, max_parts))]
fn validate_envelope(
    py: Python<'_>,
    raw: &Bound<'_, PyBytes>,
    expected: &Bound<'_, PyDict>,
    max_bytes: usize,
    max_files: usize,
    max_parts: usize,
) -> PyResult<Py<PyAny>> {
    let created_at = match expected.get_item("created_at")? {
        Some(value) if !value.is_none() => Some(value.extract::<String>()?),
        _ => None,
    };
    let expected = EnvelopeExpected {
        library_id: required::<i64>(expected, "library_id")?,
        job_id: required::<i64>(expected, "job_id")?,
        generation: required::<i64>(expected, "generation")?,
        manifest_uuid: required::<String>(expected, "manifest_uuid")?,
        created_at,
        account_id: required::<i64>(expected, "account_id")?,
        channel_id: required::<i64>(expected, "channel_id")?,
        size: required::<i64>(expected, "size")?,
        sha256: required::<String>(expected, "sha256")?,
    };
    let limits = Limits {
        max_bytes,
        max_files,
        max_parts,
    };
    // Extract every Python-owned input first.  The validation itself is pure
    // Rust (no Python object is touched inside the closure), so it can run
    // without the GIL and other Python threads/event loops keep making
    // progress while a large manifest is parsed and hashed.
    let raw_bytes = raw.as_bytes().to_vec();
    let result = py.detach(|| {
        catch_unwind(AssertUnwindSafe(|| {
            validate_core(&raw_bytes, &expected, &limits)
        }))
    });
    let result = match result {
        Ok(result) => result,
        Err(_) => {
            return Err(PyRuntimeError::new_err(
                "manifest core panicked; validation was rejected",
            ));
        }
    };
    let output = PyDict::new(py);
    output.set_item("contract_version", CONTRACT_VERSION)?;
    match result {
        Ok(validated) => {
            output.set_item("ok", true)?;
            output.set_item(
                "verification",
                json_to_py(
                    py,
                    &serde_json::to_value(&validated.verification)
                        .map_err(|error| PyRuntimeError::new_err(error.to_string()))?,
                )?,
            )?;
            output.set_item("data", json_to_py(py, &validated.data.to_json())?)?;
        }
        Err(error) => {
            output.set_item("ok", false)?;
            output.set_item("status_code", error.status_code)?;
            output.set_item("code", error.code)?;
            output.set_item("message", error.message)?;
            output.set_item(
                "verification",
                json_to_py(
                    py,
                    &serde_json::to_value(&error.verification)
                        .map_err(|error| PyRuntimeError::new_err(error.to_string()))?,
                )?,
            )?;
        }
    }
    Ok(output.into_any().unbind())
}

#[pyfunction]
fn contract_version() -> u32 {
    CONTRACT_VERSION
}

#[pyfunction]
fn core_version() -> &'static str {
    env!("CARGO_PKG_VERSION")
}

#[pyfunction]
fn engine_name() -> &'static str {
    "rust"
}

#[pymodule]
fn tgcopy_manifest_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(validate_envelope, module)?)?;
    module.add_function(wrap_pyfunction!(contract_version, module)?)?;
    module.add_function(wrap_pyfunction!(core_version, module)?)?;
    module.add_function(wrap_pyfunction!(engine_name, module)?)?;
    module.add("CONTRACT_VERSION", CONTRACT_VERSION)?;
    module.add("GIL_RELEASED", true)?;
    Ok(())
}
