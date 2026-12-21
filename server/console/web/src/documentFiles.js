const linkPattern = /!?\[[^\]\n]*\]\((?:<([^<>\n]+)>|([^\s()]+))(?:\s+"[^"\n]*")?\)/g;

const mediaTypes = {
  pdf: 'application/pdf', png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg',
  gif: 'image/gif', webp: 'image/webp', mp4: 'video/mp4', m4v: 'video/mp4',
  mov: 'video/quicktime', webm: 'video/webm',
};
const uriScheme = /^[A-Za-z][A-Za-z0-9+.-]*:/;
const fileName = reference => decodeURIComponent(reference.split('#')[0]).split(/[\\/]/).at(-1);
function mimeType(reference) {
  const extension = fileName(reference).toLowerCase().match(/\.([a-z0-9]+)$/)?.[1];
  return Object.prototype.hasOwnProperty.call(mediaTypes, extension) ? mediaTypes[extension] : undefined;
}

export function localMedia(value) {
  if (typeof value !== 'string' || !value || value.length > 4096 || uriScheme.test(value)) return false;
  try {
    const path = decodeURIComponent(value.split('#')[0]);
    return !uriScheme.test(path) && !path.includes('\0') &&
      !path.startsWith('//') && !path.startsWith('\\\\') && Boolean(mimeType(value));
  } catch {
    return false;
  }
}

export const localPdf = value => localMedia(value) && mimeType(value) === 'application/pdf';

export function documentReferences(event) {
  if (event.role === 'tool' && (event.tool_name || event.text || '').split('__').at(-1) === 'SendUserFile') {
    return Array.isArray(event.input?.files) ? event.input.files.slice(0,24).filter(localMedia) : [];
  }
  if (event.role !== 'assistant') return [];
  return [...(event.text || '').matchAll(linkPattern)].map(m=>m[1]||m[2]).filter(localMedia);
}

function matchingSentCards(tool, card, references) {
  return tool?.role === 'tool' && references.length > 0 && tool.seq != null &&
    card?.role === 'assistant' && card.seq === tool.seq &&
    card.attachments?.length === references.length &&
    card.attachments.every((item, i) => item.name === fileName(references[i]));
}

export function attachDocuments(events, files, pending=false, error='') {
  const byReference = new Map(files.map(file=>[file.reference,file]));
  const itemFor = (reference, previous) => {
    const registered = byReference.get(reference);
    if (registered?.available) return registered;
    if (previous?.available) return previous;
    return registered || {
      reference, name: fileName(reference), mime: mimeType(reference), source: 'document',
      available: false, pending, error: error || 'document_file_unavailable',
    };
  };
  return events.map((event, eventIndex) => {
    const previous = events[eventIndex - 1];
    const previousReferences = previous ? documentReferences(previous) : [];
    if (matchingSentCards(previous, event, previousReferences)) {
      return {...event, attachments: event.attachments.map((item, i) => itemFor(previousReferences[i], item))};
    }
    const refs = documentReferences(event);
    if (!refs.length) return event;
    // The native transcript already rendered the exact tool's cards.
    if (matchingSentCards(event, events[eventIndex + 1], refs)) return event;
    const attachments = [...(event.attachments || [])];
    for (const reference of refs) {
      const registered = byReference.get(reference);
      const index = attachments.findIndex(old => old.reference === reference || (registered?.id && old.id === registered.id));
      const item = itemFor(reference, attachments[index]);
      if(index<0)attachments.push(item);
      else attachments[index]=item;
    }
    return {...event,attachments};
  });
}

export function registeredReference(urls,value) {
  if(urls.has(value))return urls.get(value);
  try{return urls.get(decodeURIComponent(value));}catch{return undefined;}
}

export function documentReadKey(events) {
  return JSON.stringify([...new Set(events.flatMap(documentReferences))].sort());
}
