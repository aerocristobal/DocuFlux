import { describe, it, expect } from 'vitest';

require('./helpers/chrome-mock');

const delivery = require('../delivery.js');

describe('delivery.js constants', () => {
  it('exports expected constants', () => {
    expect(delivery.DEFAULT_SERVER_URL).toBe('http://localhost:5000');
    expect(delivery.OUTBOX_DB_NAME).toBe('docuflux_outbox');
    expect(delivery.OUTBOX_DB_VERSION).toBe(3);
    expect(delivery.OUTBOX_STORE).toBe('pending_pages');
    expect(delivery.SEPARATE_UPLOAD_THRESHOLD_KB).toBe(500);
  });
});
