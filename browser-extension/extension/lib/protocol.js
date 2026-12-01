export const PROTOCOL_VERSION = '1.0';

export const DEFAULT_BRIDGE_URL = 'ws://127.0.0.1:8765/ws/extension';

export const MSG_TYPES = Object.freeze({
  HELLO: 'hello',
  HELLO_ACK: 'hello.ack',
  PING: 'ping',
  PONG: 'pong',
  COMMAND: 'command',
  RESPONSE: 'response',
  EVENT: 'event',
  ERROR: 'error',
});

export const ERROR_CODES = Object.freeze({
  INVALID_MESSAGE: 'INVALID_MESSAGE',
  UNAUTHORIZED: 'UNAUTHORIZED',
  UNKNOWN_METHOD: 'UNKNOWN_METHOD',
  INVALID_PARAMS: 'INVALID_PARAMS',
  NO_ACTIVE_TAB: 'NO_ACTIVE_TAB',
  TAB_NOT_FOUND: 'TAB_NOT_FOUND',
  CDP_ERROR: 'CDP_ERROR',
  TIMEOUT: 'TIMEOUT',
  COMMAND_FAILED: 'COMMAND_FAILED',
});

export class PaxError extends Error {
  constructor(code, message, details = undefined) {
    super(message);
    this.name = 'PaxError';
    this.code = code || ERROR_CODES.COMMAND_FAILED;
    this.details = details;
  }

  toJSON() {
    const out = {
      code: this.code,
      message: this.message,
    };
    if (this.details !== undefined) {
      out.details = this.details;
    }
    return out;
  }
}

export function buildResponseOk(id, result) {
  return {
    type: MSG_TYPES.RESPONSE,
    id,
    ok: true,
    result: result === undefined ? null : result,
  };
}

export function buildResponseError(id, err) {
  const error =
    err instanceof PaxError
      ? err.toJSON()
      : {
          code: err?.code || ERROR_CODES.COMMAND_FAILED,
          message: err?.message || String(err),
        };
  return {
    type: MSG_TYPES.RESPONSE,
    id,
    ok: false,
    error,
  };
}

export function buildEvent(event, data) {
  return {
    type: MSG_TYPES.EVENT,
    event,
    ts: Date.now(),
    data,
  };
}
