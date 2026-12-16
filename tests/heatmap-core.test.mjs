import test from "node:test";
import assert from "node:assert/strict";
import { deflateRawSync } from "node:zlib";
import { parseCsv, parseFit, readZip } from "../site/core.mjs";

function makeFit(body) {
  const fit = new Uint8Array(14 + body.length + 2);
  fit[0] = 14;
  fit[1] = 0x10;
  new DataView(fit.buffer).setUint32(4, body.length, true);
  fit.set(new TextEncoder().encode(".FIT"), 8);
  fit.set(body, 14);
  return fit.buffer;
}

function fitRecord(lat, lon, timestamp, { compressed = false, developer = [] } = {}) {
  const record = new Uint8Array(8 + (compressed ? 0 : 4) + developer.length);
  const view = new DataView(record.buffer);
  view.setInt32(0, Math.round(lat * 2 ** 31 / 180), true);
  view.setInt32(4, Math.round(lon * 2 ** 31 / 180), true);
  if (!compressed) view.setUint32(8, timestamp, true);
  record.set(developer, compressed ? 8 : 12);
  return [compressed ? 0x80 | (timestamp & 0x1f) : 0, ...record];
}

test("CSV parser keeps commas and escaped quotes inside fields", () => {
  const rows = parseCsv('\uFEFFActivity Type,Activity Name,Filename\r\nRun,"Park, ""loop""",activities/a.fit\r\n');
  assert.deepEqual(rows, [{
    "Activity Type": "Run",
    "Activity Name": 'Park, "loop"',
    Filename: "activities/a.fit",
  }]);
});

test("FIT parser decodes coordinates, heart rate, altitude, speed, and timestamps", () => {
  const descriptors = [
    [0, 4, 0x85], [1, 4, 0x85], [3, 1, 0x02],
    [253, 4, 0x86], [78, 4, 0x86], [6, 2, 0x84],
  ];
  const body = [];
  body.push(0x40, 0, 0, 20, 0, descriptors.length);
  for (const descriptor of descriptors) body.push(...descriptor);
  for (const [lat, lon, hr, timestamp, altitude, speed] of [
    [37.5, -122.2, 130, 1000, 20, 3000],
    [37.5001, -122.1999, 132, 1001, 22, 3200],
  ]) {
    body.push(0);
    const record = new ArrayBuffer(19);
    const view = new DataView(record);
    let offset = 0;
    view.setInt32(offset, Math.round(lat * 2 ** 31 / 180), true); offset += 4;
    view.setInt32(offset, Math.round(lon * 2 ** 31 / 180), true); offset += 4;
    view.setUint8(offset, hr); offset += 1;
    view.setUint32(offset, timestamp, true); offset += 4;
    view.setUint32(offset, (altitude + 500) * 5, true); offset += 4;
    view.setUint16(offset, speed, true);
    body.push(...new Uint8Array(record));
  }
  const fit = new Uint8Array(14 + body.length + 2);
  fit[0] = 14;
  fit[1] = 0x10;
  new DataView(fit.buffer).setUint32(4, body.length, true);
  fit.set(new TextEncoder().encode(".FIT"), 8);
  fit.set(body, 14);
  const points = parseFit(fit.buffer);
  assert.equal(points.length, 2);
  assert.ok(Math.abs(points[0].lat - 37.5) < 0.00001);
  assert.ok(Math.abs(points[0].lon + 122.2) < 0.00001);
  assert.equal(points[0].hr, 130);
  assert.equal(points[0].alt, 20);
  assert.equal(points[0].speed, 3);
  assert.equal(points[1].time - points[0].time, 1);
});

test("FIT parser omits the timestamp field from compressed timestamp records", () => {
  const body = [0x40, 0, 0, 20, 0, 3, 0, 4, 0x85, 1, 4, 0x85, 253, 4, 0x86];
  body.push(...fitRecord(37.5, -122.2, 1000));
  body.push(...fitRecord(37.5001, -122.1999, 1001, { compressed: true }));
  body.push(...fitRecord(37.5002, -122.1998, 1002));

  const points = parseFit(makeFit(body));
  assert.equal(points.length, 3);
  assert.ok(Math.abs(points[1].lat - 37.5001) < 0.00001);
  assert.ok(Math.abs(points[1].lon + 122.1999) < 0.00001);
  assert.equal(points[1].time - points[0].time, 1);
  assert.ok(Math.abs(points[2].lat - 37.5002) < 0.00001);
  assert.equal(points[2].time - points[1].time, 1);
});

test("FIT parser consumes developer fields using the message definition", () => {
  const body = [0x60, 0, 0, 20, 0, 3, 0, 4, 0x85, 1, 4, 0x85, 253, 4, 0x86, 1, 7, 2, 0];
  body.push(...fitRecord(37.5, -122.2, 1000, { developer: [1, 2] }));
  body.push(...fitRecord(37.5001, -122.1999, 1001, { developer: [3, 4] }));

  const points = parseFit(makeFit(body));
  assert.equal(points.length, 2);
  assert.equal(points[1].time - points[0].time, 1);
  assert.ok(Math.abs(points[1].lat - 37.5001) < 0.00001);
});

test("ZIP reader extracts stored entries using the central directory", async () => {
  const name = new TextEncoder().encode("activities.csv");
  const content = new TextEncoder().encode("Activity Type\nRun\n");
  const local = new Uint8Array(30 + name.length + content.length);
  const localView = new DataView(local.buffer);
  localView.setUint32(0, 0x04034b50, true);
  localView.setUint16(8, 0, true);
  localView.setUint32(18, content.length, true);
  localView.setUint32(22, content.length, true);
  localView.setUint16(26, name.length, true);
  local.set(name, 30);
  local.set(content, 30 + name.length);

  const central = new Uint8Array(46 + name.length);
  const centralView = new DataView(central.buffer);
  centralView.setUint32(0, 0x02014b50, true);
  centralView.setUint16(10, 0, true);
  centralView.setUint32(20, content.length, true);
  centralView.setUint32(24, content.length, true);
  centralView.setUint16(28, name.length, true);
  centralView.setUint32(42, 0, true);
  central.set(name, 46);

  const end = new Uint8Array(22);
  const endView = new DataView(end.buffer);
  endView.setUint32(0, 0x06054b50, true);
  endView.setUint16(8, 1, true);
  endView.setUint16(10, 1, true);
  endView.setUint32(12, central.length, true);
  endView.setUint32(16, local.length, true);
  const zip = new Uint8Array(local.length + central.length + end.length);
  zip.set(local);
  zip.set(central, local.length);
  zip.set(end, local.length + central.length);

  const files = await readZip(zip.buffer);
  assert.equal(new TextDecoder().decode(files.get("activities.csv")), "Activity Type\nRun\n");
});

test("ZIP reader inflates deflated entries", async () => {
  const name = new TextEncoder().encode("activities/a.fit.gz");
  const content = new TextEncoder().encode("fit-track-data");
  const compressed = deflateRawSync(content);
  const local = new Uint8Array(30 + name.length + compressed.length);
  const localView = new DataView(local.buffer);
  localView.setUint32(0, 0x04034b50, true);
  localView.setUint16(6, 0, true);
  localView.setUint16(8, 8, true);
  localView.setUint32(18, compressed.length, true);
  localView.setUint32(22, content.length, true);
  localView.setUint16(26, name.length, true);
  local.set(name, 30);
  local.set(compressed, 30 + name.length);

  const central = new Uint8Array(46 + name.length);
  const centralView = new DataView(central.buffer);
  centralView.setUint32(0, 0x02014b50, true);
  centralView.setUint16(10, 8, true);
  centralView.setUint32(20, compressed.length, true);
  centralView.setUint32(24, content.length, true);
  centralView.setUint16(28, name.length, true);
  centralView.setUint32(42, 0, true);
  central.set(name, 46);

  const end = new Uint8Array(22);
  const endView = new DataView(end.buffer);
  endView.setUint32(0, 0x06054b50, true);
  endView.setUint16(8, 1, true);
  endView.setUint16(10, 1, true);
  endView.setUint32(12, central.length, true);
  endView.setUint32(16, local.length, true);
  const zip = new Uint8Array(local.length + central.length + end.length);
  zip.set(local);
  zip.set(central, local.length);
  zip.set(end, local.length + central.length);

  const files = await readZip(zip.buffer);
  assert.equal(new TextDecoder().decode(files.get("activities/a.fit.gz")), "fit-track-data");
});
