const textDecoder = new TextDecoder();

export function parseCsv(text) {
  const rows = [];
  let row = [];
  let field = "";
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const char = text[i];
    if (quoted) {
      if (char === '"' && text[i + 1] === '"') {
        field += '"';
        i += 1;
      } else if (char === '"') {
        quoted = false;
      } else {
        field += char;
      }
    } else if (char === '"') {
      quoted = true;
    } else if (char === ",") {
      row.push(field);
      field = "";
    } else if (char === "\n") {
      row.push(field.replace(/\r$/, ""));
      if (row.some((cell) => cell !== "")) rows.push(row);
      row = [];
      field = "";
    } else {
      field += char;
    }
  }
  row.push(field.replace(/\r$/, ""));
  if (row.some((cell) => cell !== "")) rows.push(row);
  if (rows.length < 2) throw new Error("The ZIP must contain a non-empty activities.csv file.");
  const headers = rows[0].map((header) => header.trim().replace(/^\uFEFF/, ""));
  return rows.slice(1).map((cells) =>
    Object.fromEntries(headers.map((header, index) => [header, cells[index] ?? ""])),
  );
}

export function parseGpx(xmlText) {
  const doc = new DOMParser().parseFromString(xmlText, "application/xml");
  if (doc.querySelector("parsererror")) throw new Error("A GPX activity could not be read.");
  const points = Array.from(doc.getElementsByTagNameNS("*", "trkpt"), (point) => {
    const lat = Number(point.getAttribute("lat"));
    const lon = Number(point.getAttribute("lon"));
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return null;
    const childText = (tag) => {
      const el = point.getElementsByTagNameNS("*", tag)[0];
      return el?.textContent ? Number(el.textContent) : null;
    };
    const time = point.getElementsByTagNameNS("*", "time")[0]?.textContent;
    return {
      lat, lon, alt: childText("ele"), hr: childText("hr"),
      time: time ? Date.parse(time) / 1000 : null, speed: null,
    };
  }).filter(Boolean);
  return addInferredSpeeds(points);
}

function readFitValue(view, offset, size, baseType, bigEndian) {
  const type = baseType & 0x1f;
  if (type === 0x00 || type === 0x02 || type === 0x0a || type === 0x0d) return view.getUint8(offset);
  if (type === 0x01) return view.getInt8(offset);
  if (type === 0x03) return size >= 2 ? view.getInt16(offset, !bigEndian) : null;
  if (type === 0x04 || type === 0x0b) return size >= 2 ? view.getUint16(offset, !bigEndian) : null;
  if (type === 0x05) return size >= 4 ? view.getInt32(offset, !bigEndian) : null;
  if (type === 0x06 || type === 0x0c) return size >= 4 ? view.getUint32(offset, !bigEndian) : null;
  return null;
}

export function parseFit(buffer) {
  const bytes = new Uint8Array(buffer);
  const view = new DataView(buffer);
  if (bytes.length < 12 || textDecoder.decode(bytes.subarray(8, 12)) !== ".FIT") {
    throw new Error("An activity file is not a valid FIT file.");
  }
  const headerSize = bytes[0];
  const dataEnd = Math.min(headerSize + view.getUint32(4, true), bytes.length);
  const definitions = new Map();
  const points = [];
  let offset = headerSize;
  let lastTimestamp = null;
  while (offset < dataEnd) {
    const recordHeader = bytes[offset++];
    const compressed = (recordHeader & 0x80) !== 0;
    const definition = !compressed && (recordHeader & 0x40) !== 0;
    const developer = !compressed && (recordHeader & 0x20) !== 0;
    const localType = compressed ? (recordHeader >> 5) & 0x03 : recordHeader & 0x0f;
    if (definition) {
      if (offset + 5 > dataEnd) break;
      offset += 1;
      const bigEndian = bytes[offset++] !== 0;
      const globalType = view.getUint16(offset, !bigEndian);
      offset += 2;
      const fieldCount = bytes[offset++];
      const fields = [];
      for (let i = 0; i < fieldCount; i += 1) {
        if (offset + 3 > dataEnd) break;
        fields.push({ number: bytes[offset], size: bytes[offset + 1], type: bytes[offset + 2] });
        offset += 3;
      }
      const developerFields = [];
      if (developer) {
        const devCount = bytes[offset++] ?? 0;
        for (let i = 0; i < devCount; i += 1) {
          if (offset + 3 > dataEnd) break;
          developerFields.push(bytes[offset + 1]);
          offset += 3;
        }
      }
      definitions.set(localType, { globalType, fields, bigEndian, developerFields });
      continue;
    }

    const def = definitions.get(localType);
    if (!def) throw new Error("The FIT file is missing a message definition.");
    const values = new Map();
    for (const field of def.fields) {
      if (compressed && field.number === 253) continue;
      if (offset + field.size > dataEnd) {
        offset = dataEnd;
        break;
      }
      const value = readFitValue(view, offset, field.size, field.type, def.bigEndian);
      values.set(field.number, value);
      offset += field.size;
    }
    offset += def.developerFields.reduce((total, size) => total + size, 0);
    if (def.globalType !== 20) continue;

    let timestamp = values.get(253);
    if (compressed && lastTimestamp !== null) {
      timestamp = (lastTimestamp & ~0x1f) | (recordHeader & 0x1f);
      if (timestamp < lastTimestamp) timestamp += 0x20;
    }
    if (Number.isFinite(timestamp)) lastTimestamp = timestamp;
    const latRaw = values.get(0);
    const lonRaw = values.get(1);
    if (!Number.isFinite(latRaw) || !Number.isFinite(lonRaw) ||
        latRaw === 0x7fffffff || lonRaw === 0x7fffffff) continue;
    const speedRaw = values.get(73) ?? values.get(6);
    const altRaw = values.get(78) ?? values.get(2);
    points.push({
      lat: latRaw * (180 / 2 ** 31),
      lon: lonRaw * (180 / 2 ** 31),
      speed: Number.isFinite(speedRaw) ? speedRaw / 1000 : null,
      hr: values.get(3),
      alt: Number.isFinite(altRaw) && altRaw !== 0xffffffff && altRaw !== 0xffff
        ? altRaw / 5 - 500 : null,
      time: Number.isFinite(timestamp) ? timestamp : null,
    });
  }
  return addInferredSpeeds(points);
}

function addInferredSpeeds(points) {
  for (let i = 1; i < points.length; i += 1) {
    if (Number.isFinite(points[i].speed) || !Number.isFinite(points[i - 1].time) ||
        !Number.isFinite(points[i].time) || points[i].time <= points[i - 1].time) continue;
    const distance = haversineMeters(points[i - 1], points[i]);
    const speed = distance / (points[i].time - points[i - 1].time);
    if (speed >= 0 && speed <= 15) points[i].speed = speed;
  }
  return points;
}

export function haversineMeters(a, b) {
  const radians = (degrees) => degrees * Math.PI / 180;
  const dLat = radians(b.lat - a.lat);
  const dLon = radians(b.lon - a.lon);
  const v = Math.sin(dLat / 2) ** 2 +
    Math.cos(radians(a.lat)) * Math.cos(radians(b.lat)) * Math.sin(dLon / 2) ** 2;
  return 6371000 * 2 * Math.asin(Math.sqrt(v));
}

export async function readZip(buffer) {
  const bytes = new Uint8Array(buffer);
  const view = new DataView(buffer);
  let end = -1;
  for (let i = Math.max(0, bytes.length - 65557); i <= bytes.length - 22; i += 1) {
    if (view.getUint32(i, true) === 0x06054b50) end = i;
  }
  if (end < 0) throw new Error("This file is not a valid ZIP archive.");
  const count = view.getUint16(end + 10, true);
  let cursor = view.getUint32(end + 16, true);
  const files = new Map();
  for (let i = 0; i < count; i += 1) {
    if (view.getUint32(cursor, true) !== 0x02014b50) throw new Error("The ZIP directory is invalid.");
    const method = view.getUint16(cursor + 10, true);
    const compressedSize = view.getUint32(cursor + 20, true);
    const nameLength = view.getUint16(cursor + 28, true);
    const extraLength = view.getUint16(cursor + 30, true);
    const commentLength = view.getUint16(cursor + 32, true);
    const localOffset = view.getUint32(cursor + 42, true);
    const name = textDecoder.decode(bytes.subarray(cursor + 46, cursor + 46 + nameLength));
    cursor += 46 + nameLength + extraLength + commentLength;
    if (name.endsWith("/")) continue;
    if (view.getUint32(localOffset, true) !== 0x04034b50) throw new Error("A ZIP entry is invalid.");
    const localNameLength = view.getUint16(localOffset + 26, true);
    const localExtraLength = view.getUint16(localOffset + 28, true);
    const dataStart = localOffset + 30 + localNameLength + localExtraLength;
    const compressed = bytes.slice(dataStart, dataStart + compressedSize);
    let data;
    if (method === 0) {
      data = compressed;
    } else if (method === 8 && typeof DecompressionStream !== "undefined") {
      const stream = new Blob([compressed]).stream().pipeThrough(new DecompressionStream("deflate-raw"));
      data = new Uint8Array(await new Response(stream).arrayBuffer());
    } else {
      throw new Error("This browser cannot decompress this ZIP file. Try a current version of Chrome, Edge, or Firefox.");
    }
    files.set(name.replaceAll("\\", "/").toLowerCase(), data);
  }
  return files;
}
