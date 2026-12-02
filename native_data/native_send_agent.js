'use strict';

// Persistent native executor + send_text_message RPC agent for pinned Linux WeChat 4.1.13.29.
// Host-side SHA-256 and runtime byte prologue checks enforce binary identity before dispatch.

const OFFSETS = {
  appGlobal: 0xacef7d0,
  executorOffset: 0x290,
  typeInfo: 0xa675270,
  post: 0x6247960,
  location: 0x453fbc0,
  weakRelease: 0x45381d0,
  sendAdapter: 0x6f19480,
};

const PROLOGUES = {
  post: '55415741564154534881ec60010000',
  location: '534889fb4c8b442408e842faffff4889d8',
  weakRelease: '488b47104885c0741348c7c0ffffffff',
  sendAdapter: '415741564154534881ec980000004889',
};

const runtime = {
  initialized: false,
  mainBase: null,
  executor: null,
  postAddr: null,
  locationAddr: null,
  weakReleaseAddr: null,
  sendAdapterAddr: null,
  typeInfoPtr: null,
  probeModule: null,
  counts: null,
  capture: null,
  submitFn: null,
  idleFn: null,
  noopTask: null,
  noopRan: false,
  noopError: '',
  executorTid: 0,
  sendAdapterFn: null,
  calls: {},
};

function verifyPrologue(base, offset, hex, label) {
  const ptrAddr = base.add(offset);
  const expected = hex.match(/../g).map(b => parseInt(b, 16));
  for (let i = 0; i < expected.length; i++) {
    if (ptrAddr.add(i).readU8() !== expected[i]) {
      throw new Error(`Prologue mismatch for ${label} at +0x${offset.toString(16)}`);
    }
  }
  return ptrAddr;
}

function readCppString(address) {
  if (address.isNull()) {
    throw new Error('Null std::string pointer');
  }
  const flag = address.readU8();
  let length;
  let dataPtr;
  if ((flag & 1) === 0) {
    length = flag >>> 1;
    if (length > 22) {
      throw new Error('Invalid libc++ short-string length');
    }
    dataPtr = address.add(1);
  } else {
    length = address.add(8).readU64().toNumber();
    dataPtr = address.add(16).readPointer();
    if (length !== 0 && dataPtr.isNull()) {
      throw new Error('Null libc++ long-string data');
    }
  }
  return length === 0 ? '' : dataPtr.readUtf8String(length);
}

function makeAsciiCppString(text) {
  if (typeof text !== 'string' || !/^[\x20-\x7e]*$/.test(text)) {
    throw new Error('Expected printable ASCII-escaped JSON payload');
  }
  const obj = Memory.alloc(24);
  obj.writeByteArray(new Uint8Array(24));
  let storage = null;
  if (text.length <= 22) {
    obj.writeU8(text.length << 1);
    obj.add(1).writeUtf8String(text);
  } else {
    const cap = Math.ceil((text.length + 1) / 16) * 16;
    storage = Memory.alloc(cap);
    storage.writeUtf8String(text);
    obj.writeU64(uint64(cap).or(1));
    obj.add(8).writeU64(text.length);
    obj.add(16).writePointer(storage);
  }
  return { obj, storage };
}

function reapCompletedCalls() {
  if (!runtime.idleFn || runtime.idleFn(runtime.counts) === 0) {
    return;
  }
  const now = Date.now();
  for (const id of Object.keys(runtime.calls)) {
    const rec = runtime.calls[id];
    if ((rec.completed && rec.destroyed) || (rec.destroyed && now - rec.createdAt > 30000)) {
      delete runtime.calls[id];
    }
  }
}

rpc.exports = {
  setup(probePath) {
    if (runtime.initialized) {
      return {
        alreadyInitialized: true,
        executorTid: runtime.executorTid,
        noopRan: runtime.noopRan,
      };
    }
    if (Process.arch !== 'x64' || Process.pointerSize !== 8) {
      throw new Error(`Unsupported architecture: ${Process.arch}/${Process.pointerSize}`);
    }
    const main = Process.getModuleByName('wechat');
    const postAddr = verifyPrologue(main.base, OFFSETS.post, PROLOGUES.post, 'post');
    const locationAddr = verifyPrologue(main.base, OFFSETS.location, PROLOGUES.location, 'location');
    const weakReleaseAddr = verifyPrologue(main.base, OFFSETS.weakRelease, PROLOGUES.weakRelease, 'weakRelease');
    const sendAdapterAddr = verifyPrologue(main.base, OFFSETS.sendAdapter, PROLOGUES.sendAdapter, 'sendAdapter');

    const appPtr = main.base.add(OFFSETS.appGlobal).readPointer();
    if (appPtr.isNull()) {
      throw new Error('Application global pointer is null (not initialized)');
    }
    const executorPtr = appPtr.add(OFFSETS.executorOffset).readPointer();
    if (executorPtr.isNull()) {
      throw new Error('Application executor pointer is null');
    }
    const typeInfoPtr = main.base.add(OFFSETS.typeInfo).readPointer();
    if (typeInfoPtr.isNull()) {
      throw new Error('Class type_info vptr is null');
    }

    const probeModule = Module.load(probePath);
    const getFn = (name, ret, args) => new NativeFunction(probeModule.getExportByName(name), ret, args);
    const countsSize = getFn('rh_counts_size', 'ulong', [])().toNumber();
    const captureSize = getFn('rh_capture_size', 'ulong', [])().toNumber();
    const counts = Memory.alloc(countsSize);
    counts.writeByteArray(new Uint8Array(countsSize));
    const capture = Memory.alloc(captureSize);
    capture.writeByteArray(new Uint8Array(captureSize));

    const submitFn = getFn('rh_submit_callback', 'int', Array(9).fill('pointer'));
    const idleFn = getFn('rh_is_idle', 'int', ['pointer']);
    const sendAdapterFn = new NativeFunction(sendAdapterAddr, 'void', ['pointer', 'pointer', 'pointer', 'pointer']);

    const noopTask = new NativeCallback(_userdata => {
      try {
        runtime.executorTid = Process.getCurrentThreadId();
        runtime.noopRan = true;
      } catch (err) {
        runtime.noopError = String(err);
      }
    }, 'void', ['pointer']);

    const rc = submitFn(
      executorPtr,
      postAddr,
      locationAddr,
      weakReleaseAddr,
      noopTask,
      ptr(0),
      capture,
      counts,
      typeInfoPtr
    );
    if (rc !== 0) {
      throw new Error(`rh_submit_callback noop failed with rc=${rc}`);
    }

    Object.assign(runtime, {
      initialized: true,
      mainBase: main.base,
      executor: executorPtr,
      postAddr,
      locationAddr,
      weakReleaseAddr,
      sendAdapterAddr,
      typeInfoPtr,
      probeModule,
      counts,
      capture,
      submitFn,
      idleFn,
      noopTask,
      sendAdapterFn,
    });
    return { alreadyInitialized: false, noopSubmitted: true };
  },

  noopStatus() {
    if (!runtime.initialized) {
      return { initialized: false, idle: false, noopRan: false, executorTid: 0 };
    }
    return {
      initialized: true,
      idle: runtime.idleFn(runtime.counts) !== 0,
      noopRan: runtime.noopRan,
      noopError: runtime.noopError,
      executorTid: runtime.executorTid,
      allocations: runtime.counts.readU64().toString(),
      frees: runtime.counts.add(40).readU64().toString(),
      live: runtime.counts.add(56).readU64().toString(),
    };
  },

  startSend(callId, jsonPayload) {
    if (!runtime.initialized || !runtime.noopRan || runtime.executorTid <= 0) {
      throw new Error('NativeSendAgentNotInitialized');
    }
    if (typeof callId !== 'string' || !callId || Object.prototype.hasOwnProperty.call(runtime.calls, callId)) {
      throw new Error('InvalidOrDuplicateCallId');
    }
    reapCompletedCalls();
    if (runtime.idleFn(runtime.counts) === 0) {
      throw new Error('NativeExecutorBusy');
    }

    const inputStr = makeAsciiCppString(jsonPayload);
    const context = Memory.alloc(24);
    context.writeByteArray(new Uint8Array(24));
    const callbackObject = Memory.alloc(32);
    callbackObject.writeByteArray(new Uint8Array(32));
    const wrapper = Memory.alloc(8);

    const rec = {
      id: callId,
      createdAt: Date.now(),
      inputStr,
      context,
      callbackObject,
      wrapper,
      invoked: false,
      completed: false,
      destroyed: false,
      output: null,
      error: '',
      adapterError: '',
      invokeCb: null,
      destroyCb: null,
      queryCb: null,
      taskCb: null,
    };

    rec.invokeCb = new NativeCallback((self, outputPtr, errorPtr) => {
      try {
        if (!self.equals(rec.callbackObject)) {
          rec.adapterError = 'Unexpected completion self pointer';
          return;
        }
        rec.output = readCppString(outputPtr);
        rec.error = readCppString(errorPtr);
      } catch (err) {
        rec.adapterError = `CompletionDecodeError: ${err}`;
      } finally {
        rec.completed = true;
      }
    }, 'void', ['pointer', 'pointer', 'pointer']);

    rec.destroyCb = new NativeCallback(self => {
      if (self.equals(rec.callbackObject)) {
        rec.destroyed = true;
      }
    }, 'void', ['pointer']);

    rec.queryCb = new NativeCallback((_self, kind) => (kind !== 0 ? 1 : 0), 'int', ['pointer', 'int']);

    callbackObject.writeU32(1);
    callbackObject.add(8).writePointer(rec.invokeCb);
    callbackObject.add(16).writePointer(rec.destroyCb);
    callbackObject.add(24).writePointer(rec.queryCb);
    wrapper.writePointer(callbackObject);

    rec.taskCb = new NativeCallback(_userdata => {
      if (rec.invoked) {
        rec.adapterError = 'DuplicateTaskInvocation';
        return;
      }
      if (Process.getCurrentThreadId() !== runtime.executorTid) {
        rec.adapterError = `UnexpectedThread:${Process.getCurrentThreadId()}!=expected:${runtime.executorTid}`;
        return;
      }
      rec.invoked = true;
      try {
        runtime.sendAdapterFn(ptr(0), rec.inputStr.obj, rec.context, rec.wrapper);
      } catch (err) {
        rec.adapterError = `AdapterCallError: ${err}`;
      }
    }, 'void', ['pointer']);

    runtime.calls[callId] = rec;
    const rc = runtime.submitFn(
      runtime.executor,
      runtime.postAddr,
      runtime.locationAddr,
      runtime.weakReleaseAddr,
      rec.taskCb,
      ptr(0),
      runtime.capture,
      runtime.counts,
      runtime.typeInfoPtr
    );
    if (rc !== 0) {
      delete runtime.calls[callId];
      return { dispatched: false, rc };
    }
    return { dispatched: true, rc: 0 };
  },

  pollSend(callId) {
    const rec = runtime.calls[callId];
    if (!rec) {
      return { found: false };
    }
    const idle = runtime.idleFn(runtime.counts) !== 0;
    const snapshot = {
      found: true,
      invoked: rec.invoked,
      completed: rec.completed,
      destroyed: rec.destroyed,
      idle,
      output: rec.output,
      error: rec.error,
      adapterError: rec.adapterError,
    };
    if (rec.completed && rec.destroyed && idle) {
      delete runtime.calls[callId];
    }
    return snapshot;
  },

  health() {
    reapCompletedCalls();
    return {
      initialized: runtime.initialized,
      executorTid: runtime.executorTid,
      noopRan: runtime.noopRan,
      idle: runtime.initialized ? runtime.idleFn(runtime.counts) !== 0 : true,
      activeCalls: Object.keys(runtime.calls).length,
      allocations: runtime.initialized ? runtime.counts.readU64().toString() : '0',
      frees: runtime.initialized ? runtime.counts.add(40).readU64().toString() : '0',
      live: runtime.initialized ? runtime.counts.add(56).readU64().toString() : '0',
    };
  },
};
