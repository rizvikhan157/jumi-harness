//! Jumi wrapper around the pinned `tinyasr` crate (Apache-2.0, commit
//! `c2e03f26442ab2e4b9e14c3919a85eede2f86d84`).
//!
//! Exposes one engine core through two ABIs:
//!  - a plain C ABI (`jumi_tinyasr_*`) used by the host decode test
//!    (`scripts/tinyasr_host_decode.py`, loaded with ctypes) and by `cargo test`;
//!  - the JNI exports for `dev.jumi.voice.tinyasr.TinyAsrNative` (Android arm64).
//!
//! Engine contract: one verified model pack (uncompressed `.tzf`) plus the
//! Silero VAD ONNX file, exactly one language code, decode calls serialized
//! per engine instance, zero network access, and every failure returns a
//! clear error instead of a fake transcript.

use std::ffi::{CStr, CString};
use std::os::raw::c_char;
use std::sync::{Mutex, OnceLock};

use tinyasr::{Event, Models, Transcription, DEFAULT_BEAM};

/// Crate version of the Jumi wrapper (independent from tinyasr's API version).
pub const JUMI_WRAPPER_VERSION: u32 = 1;

static LAST_ERROR: OnceLock<Mutex<String>> = OnceLock::new();

fn error_slot() -> &'static Mutex<String> {
    LAST_ERROR.get_or_init(|| Mutex::new(String::new()))
}

pub fn set_last_error(message: impl Into<String>) {
    if let Ok(mut slot) = error_slot().lock() {
        *slot = message.into();
    }
}

pub fn take_last_error() -> String {
    match error_slot().lock() {
        Ok(mut slot) => {
            let out = slot.clone();
            slot.clear();
            out
        }
        Err(_) => "error lock poisoned".to_string(),
    }
}

fn words_to_text(words: &[tinyasr::Word]) -> String {
    let mut out = String::new();
    for word in words {
        if out.is_empty() || word.join {
            out.push_str(&word.text);
        } else {
            out.push(' ');
            out.push_str(&word.text);
        }
    }
    out
}

/// One loaded pack + language. Decode is serialized inside the engine so two
/// threads can never interleave decoder state or cross packs.
pub struct Engine {
    models: Mutex<Models>,
    lang: String,
    langs: Vec<String>,
    api_version: u32,
}

impl Engine {
    pub fn create(
        asr_path: &str,
        vad_path: &str,
        lang: &str,
        threads: u32,
    ) -> Result<Box<Engine>, String> {
        let clean_lang = lang.trim();
        if clean_lang.is_empty() {
            return Err("no language given: tinyasr needs exactly one language code".into());
        }
        if clean_lang.contains([',', ';', ' ', '|', '+']) {
            return Err("several languages given: tinyasr recognizes in exactly one".into());
        }
        let mut models = Models::load_file(asr_path, vad_path)
            .map_err(|reason| format!("model load failed: {reason}"))?;
        if threads > 1 {
            models.set_threads(threads as usize);
        }
        let langs: Vec<String> = models.langs().into_iter().map(|s| s.to_string()).collect();
        // Fail at create time when the requested language is not in the pack.
        let probe = Transcription::new(&models, clean_lang, 1)
            .map_err(|reason| format!("language check failed: {reason}"))?;
        drop(probe);
        Ok(Box::new(Engine {
            models: Mutex::new(models),
            lang: clean_lang.to_string(),
            langs,
            api_version: tinyasr::version(),
        }))
    }

    pub fn decode(&self, pcm: &[f32]) -> Result<String, String> {
        if pcm.is_empty() {
            return Err("no audio samples".into());
        }
        let models = self
            .models
            .lock()
            .map_err(|_| "engine lock poisoned".to_string())?;
        let mut transcription = Transcription::new(&models, &self.lang, DEFAULT_BEAM)
            .map_err(|reason| format!("transcription init failed: {reason}"))?;
        transcription.push(pcm);
        transcription.finish();
        let mut text = String::new();
        for piece in transcription.by_ref() {
            let piece_text = words_to_text(&piece);
            if piece_text.is_empty() {
                continue;
            }
            if !text.is_empty() && !piece_text.starts_with('\n') {
                text.push(' ');
            }
            text.push_str(&piece_text);
        }
        Ok(text)
    }

    pub fn lang(&self) -> &str {
        &self.lang
    }

    pub fn langs(&self) -> &[String] {
        &self.langs
    }

    pub fn api_version(&self) -> u32 {
        self.api_version
    }
}

/// Join committed `Event` words (used by callers that drive `Session`); kept
/// here so the join rule has one implementation.
pub fn event_text(event: &Event) -> Option<String> {
    match event {
        Event::Commit(words) | Event::Replace(words) => Some(words_to_text(words)),
        Event::Partial { .. } | Event::Eou { .. } => None,
    }
}

// ---------------------------------------------------------------------------
// C ABI (host decode test via ctypes; also handy for other hosts)
// ---------------------------------------------------------------------------

#[no_mangle]
pub extern "C" fn jumi_tinyasr_version() -> u32 {
    tinyasr::version() * 100 + JUMI_WRAPPER_VERSION
}

#[no_mangle]
pub extern "C" fn jumi_tinyasr_create(
    asr_path: *const c_char,
    vad_path: *const c_char,
    lang: *const c_char,
    threads: u32,
) -> *mut Engine {
    let read = |ptr: *const c_char, name: &str| -> Result<String, String> {
        if ptr.is_null() {
            return Err(format!("{name} path is null"));
        }
        // SAFETY: caller passes a NUL-terminated UTF-8 path for the lifetime of the call.
        let value = unsafe { CStr::from_ptr(ptr) };
        value
            .to_str()
            .map(|s| s.to_string())
            .map_err(|_| format!("{name} path is not UTF-8"))
    };
    let result = (|| -> Result<Box<Engine>, String> {
        let asr = read(asr_path, "asr")?;
        let vad = read(vad_path, "vad")?;
        let lang = read(lang, "lang")?;
        Engine::create(&asr, &vad, &lang, threads)
    })();
    match result {
        Ok(engine) => Box::into_raw(engine),
        Err(reason) => {
            set_last_error(reason);
            std::ptr::null_mut()
        }
    }
}

#[no_mangle]
pub extern "C" fn jumi_tinyasr_decode(
    handle: *mut Engine,
    pcm: *const f32,
    len: usize,
) -> *mut c_char {
    if handle.is_null() {
        set_last_error("engine handle is null");
        return std::ptr::null_mut();
    }
    if pcm.is_null() || len == 0 {
        set_last_error("no audio samples");
        return std::ptr::null_mut();
    }
    // SAFETY: caller passes `len` float samples; the engine is alive for the call.
    let samples = unsafe { std::slice::from_raw_parts(pcm, len) };
    let engine = unsafe { &*handle };
    match engine.decode(samples) {
        Ok(text) => match CString::new(text) {
            Ok(c) => c.into_raw(),
            Err(_) => {
                set_last_error("transcript contained an interior NUL");
                std::ptr::null_mut()
            }
        },
        Err(reason) => {
            set_last_error(reason);
            std::ptr::null_mut()
        }
    }
}

#[no_mangle]
pub extern "C" fn jumi_tinyasr_langs(handle: *mut Engine) -> *mut c_char {
    if handle.is_null() {
        set_last_error("engine handle is null");
        return std::ptr::null_mut();
    }
    let engine = unsafe { &*handle };
    let joined = engine.langs().join(",");
    match CString::new(joined) {
        Ok(c) => c.into_raw(),
        Err(_) => std::ptr::null_mut(),
    }
}

#[no_mangle]
pub extern "C" fn jumi_tinyasr_lang(handle: *mut Engine) -> *mut c_char {
    if handle.is_null() {
        set_last_error("engine handle is null");
        return std::ptr::null_mut();
    }
    let engine = unsafe { &*handle };
    match CString::new(engine.lang()) {
        Ok(c) => c.into_raw(),
        Err(_) => std::ptr::null_mut(),
    }
}

#[no_mangle]
pub extern "C" fn jumi_tinyasr_destroy(handle: *mut Engine) {
    if !handle.is_null() {
        // SAFETY: handle came from Box::into_raw in jumi_tinyasr_create.
        unsafe {
            drop(Box::from_raw(handle));
        }
    }
}

#[no_mangle]
pub extern "C" fn jumi_tinyasr_free_string(ptr: *mut c_char) {
    if !ptr.is_null() {
        // SAFETY: ptr came from CString::into_raw in this module.
        unsafe {
            drop(CString::from_raw(ptr));
        }
    }
}

#[no_mangle]
pub extern "C" fn jumi_tinyasr_last_error() -> *mut c_char {
    match CString::new(take_last_error()) {
        Ok(c) => c.into_raw(),
        Err(_) => std::ptr::null_mut(),
    }
}

// ---------------------------------------------------------------------------
// JNI exports for dev.jumi.voice.tinyasr.TinyAsrNative
// ---------------------------------------------------------------------------

#[cfg(not(target_arch = "wasm32"))]
mod android_jni {
    use super::{take_last_error, Engine};
    use jni::objects::{JClass, JFloatArray, JString};
    use jni::sys::{jint, jlong, jstring};
    use jni::JNIEnv;

    fn to_jstring(env: &mut JNIEnv, value: &str) -> jstring {
        match env.new_string(value) {
            Ok(s) => s.into_raw(),
            Err(_) => std::ptr::null_mut(),
        }
    }

    fn read_jstring(env: &mut JNIEnv, value: &JString) -> Option<String> {
        env.get_string(value).ok().map(|s| s.into())
    }

    #[no_mangle]
    pub extern "system" fn Java_dev_jumi_voice_tinyasr_TinyAsrNative_nativeVersion(
        _env: JNIEnv,
        _class: JClass,
    ) -> jint {
        super::jumi_tinyasr_version() as jint
    }

    #[no_mangle]
    pub extern "system" fn Java_dev_jumi_voice_tinyasr_TinyAsrNative_nativeInit(
        mut env: JNIEnv,
        _class: JClass,
        asr_path: JString,
        vad_path: JString,
        lang: JString,
        threads: jint,
    ) -> jlong {
        let parsed = (|| -> Option<(String, String, String)> {
            Some((
                read_jstring(&mut env, &asr_path)?,
                read_jstring(&mut env, &vad_path)?,
                read_jstring(&mut env, &lang)?,
            ))
        })();
        let (asr, vad, lang) = match parsed {
            Some(v) => v,
            None => {
                super::set_last_error("bad string argument");
                return 0;
            }
        };
        let threads = if threads < 1 { 1 } else { threads as u32 };
        match Engine::create(&asr, &vad, &lang, threads) {
            Ok(engine) => Box::into_raw(engine) as jlong,
            Err(reason) => {
                super::set_last_error(reason);
                0
            }
        }
    }

    #[no_mangle]
    pub extern "system" fn Java_dev_jumi_voice_tinyasr_TinyAsrNative_nativeDecode(
        mut env: JNIEnv,
        _class: JClass,
        handle: jlong,
        pcm: JFloatArray,
    ) -> jstring {
        if handle == 0 {
            super::set_last_error("engine handle is null");
            return std::ptr::null_mut();
        }
        let len = match env.get_array_length(&pcm) {
            Ok(n) if n > 0 => n as usize,
            _ => {
                super::set_last_error("no audio samples");
                return std::ptr::null_mut();
            }
        };
        let mut samples = vec![0.0f32; len];
        if env.get_float_array_region(&pcm, 0, &mut samples).is_err() {
            super::set_last_error("could not read audio samples");
            return std::ptr::null_mut();
        }
        let engine = unsafe { &*(handle as *mut Engine) };
        match engine.decode(&samples) {
            Ok(text) => {
                // Zero the caller-side copy of the audio before returning.
                for s in samples.iter_mut() {
                    *s = 0.0;
                }
                to_jstring(&mut env, &text)
            }
            Err(reason) => {
                for s in samples.iter_mut() {
                    *s = 0.0;
                }
                super::set_last_error(reason);
                std::ptr::null_mut()
            }
        }
    }

    #[no_mangle]
    pub extern "system" fn Java_dev_jumi_voice_tinyasr_TinyAsrNative_nativeLangs(
        mut env: JNIEnv,
        _class: JClass,
        handle: jlong,
    ) -> jstring {
        if handle == 0 {
            return to_jstring(&mut env, "");
        }
        let engine = unsafe { &*(handle as *mut Engine) };
        to_jstring(&mut env, &engine.langs().join(","))
    }

    #[no_mangle]
    pub extern "system" fn Java_dev_jumi_voice_tinyasr_TinyAsrNative_nativeRelease(
        _env: JNIEnv,
        _class: JClass,
        handle: jlong,
    ) {
        if handle != 0 {
            unsafe {
                drop(Box::from_raw(handle as *mut Engine));
            }
        }
    }

    #[no_mangle]
    pub extern "system" fn Java_dev_jumi_voice_tinyasr_TinyAsrNative_nativeLastError(
        mut env: JNIEnv,
        _class: JClass,
    ) -> jstring {
        let msg = take_last_error();
        to_jstring(&mut env, &msg)
    }
}

// ---------------------------------------------------------------------------
// Host tests (`cargo test`): wrapper path without packs + optional real decode
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_is_reported() {
        assert!(tinyasr::version() >= 10);
        assert!(jumi_tinyasr_version() >= 1000);
    }

    #[test]
    fn create_rejects_missing_model_file() {
        let asr = CString::new("/nonexistent/nope.tzf").unwrap();
        let vad = CString::new("/nonexistent/nope.onnx").unwrap();
        let lang = CString::new("en").unwrap();
        let handle = jumi_tinyasr_create(asr.as_ptr(), vad.as_ptr(), lang.as_ptr(), 1);
        assert!(handle.is_null());
        let err = take_last_error();
        assert!(err.contains("model load failed"), "err={err}");
    }

    #[test]
    fn create_rejects_null_and_blank_language() {
        let asr = CString::new("/nonexistent/nope.tzf").unwrap();
        let vad = CString::new("/nonexistent/nope.onnx").unwrap();
        let blank = CString::new("  ").unwrap();
        let multi = CString::new("en,ru").unwrap();
        assert!(jumi_tinyasr_create(asr.as_ptr(), vad.as_ptr(), blank.as_ptr(), 1).is_null());
        assert!(take_last_error().contains("no language"));
        assert!(jumi_tinyasr_create(asr.as_ptr(), vad.as_ptr(), multi.as_ptr(), 1).is_null());
        assert!(take_last_error().contains("several languages"));
        assert!(jumi_tinyasr_create(std::ptr::null(), vad.as_ptr(), blank.as_ptr(), 1).is_null());
        assert!(take_last_error().contains("null"));
    }

    #[test]
    fn decode_rejects_null_handle_and_empty_audio() {
        let pcm = [0.0f32; 8];
        assert!(jumi_tinyasr_decode(std::ptr::null_mut(), pcm.as_ptr(), pcm.len()).is_null());
        assert!(take_last_error().contains("null"));
        // Even with a bogus pointer, null pcm is rejected before any deref.
        assert!(jumi_tinyasr_decode(1 as *mut Engine, std::ptr::null(), 0).is_null());
        assert!(take_last_error().contains("no audio"));
    }

    #[test]
    fn destroy_and_free_accept_null() {
        jumi_tinyasr_destroy(std::ptr::null_mut());
        jumi_tinyasr_free_string(std::ptr::null_mut());
    }

    /// Real decode test: only runs when the CI/local harness supplies a
    /// verified unpacked pack, VAD and a 16 kHz mono f32 raw sample file.
    #[test]
    fn decode_fixture_when_configured() {
        let (asr, vad, lang, pcm_path, keyword) = match (
            std::env::var("JUMI_TINYASR_TEST_ASR"),
            std::env::var("JUMI_TINYASR_TEST_VAD"),
            std::env::var("JUMI_TINYASR_TEST_LANG"),
            std::env::var("JUMI_TINYASR_TEST_PCM"),
            std::env::var("JUMI_TINYASR_TEST_KEYWORD"),
        ) {
            (Ok(a), Ok(v), Ok(l), Ok(p), Ok(k)) => (a, v, l, p, k),
            _ => {
                eprintln!("skip: JUMI_TINYASR_TEST_* not set");
                return;
            }
        };
        let engine = Engine::create(&asr, &vad, &lang, 2).expect("engine create");
        assert!(engine.langs().iter().any(|l| l.eq_ignore_ascii_case(&lang)));
        let raw = std::fs::read(&pcm_path).expect("read pcm");
        assert_eq!(raw.len() % 4, 0);
        let pcm: Vec<f32> = raw
            .chunks_exact(4)
            .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]))
            .collect();
        let text = engine.decode(&pcm).expect("decode");
        eprintln!("tinyasr decoded ({lang}): {text}");
        assert!(!text.trim().is_empty(), "empty transcript");
        let haystack = text.to_lowercase();
        for word in keyword
            .to_lowercase()
            .split('|')
            .filter(|w| !w.trim().is_empty())
        {
            assert!(
                haystack.contains(word.trim()),
                "transcript {text:?} missing keyword {word:?}"
            );
        }
    }
}
