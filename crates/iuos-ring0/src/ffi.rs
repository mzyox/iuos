use std::ffi::{CStr, CString, c_char};
use std::panic::catch_unwind;
use std::ptr::null_mut;
use std::sync::Mutex;

use crate::{Ring0Kernel, error_json};

pub struct Ring0Handle(Mutex<Ring0Kernel>);

/// Create an independent instance. A null secret requests a random key.
///
/// # Safety
/// A nonnull secret must point to a readable NUL-terminated byte string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn iuos_ring0_create(secret_ptr: *const c_char) -> *mut Ring0Handle {
    catch_unwind(|| {
        let secret = if secret_ptr.is_null() {
            None
        } else {
            Some(unsafe { CStr::from_ptr(secret_ptr) }.to_bytes())
        };
        match Ring0Kernel::new(secret) {
            Ok(kernel) => Box::into_raw(Box::new(Ring0Handle(Mutex::new(kernel)))),
            Err(_) => null_mut(),
        }
    })
    .unwrap_or(null_mut())
}

/// Dispatch a UTF-8 JSON command and return an owned JSON response.
///
/// # Safety
/// A nonnull handle must point to a live instance for the duration of the call.
/// A nonnull request must point to a readable NUL-terminated byte string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn iuos_ring0_call(
    handle: *mut Ring0Handle,
    req_ptr: *const c_char,
) -> *mut c_char {
    let result = catch_unwind(|| {
        let Some(instance) = (unsafe { handle.as_ref() }) else {
            return error_json("Ring-0 handle is null");
        };
        if req_ptr.is_null() {
            return error_json("Ring-0 request is null");
        }
        let Ok(request) = unsafe { CStr::from_ptr(req_ptr) }.to_str() else {
            return error_json("Ring-0 request must be UTF-8");
        };
        match instance.0.lock() {
            Ok(mut kernel) => kernel.dispatch_json(request),
            Err(_) => error_json("Ring-0 instance is unavailable after a panic"),
        }
    });
    match result {
        Ok(response) => CString::new(response).map_or(null_mut(), CString::into_raw),
        Err(_) => c"{\"ok\":false,\"error\":\"Ring-0 internal panic\"}".to_owned().into_raw(),
    }
}

/// Free a response returned by `iuos_ring0_call`.
///
/// # Safety
/// A nonnull pointer must be an unmodified response that has yet to be freed.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn iuos_ring0_free_string(ptr: *mut c_char) {
    if !ptr.is_null() {
        let _ = catch_unwind(|| drop(unsafe { CString::from_raw(ptr) }));
    }
}

/// Destroy a previously created instance.
///
/// # Safety
/// A nonnull handle must be live with no calls in progress or scheduled.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn iuos_ring0_destroy(handle: *mut Ring0Handle) {
    if !handle.is_null() {
        let _ = catch_unwind(|| drop(unsafe { Box::from_raw(handle) }));
    }
}
