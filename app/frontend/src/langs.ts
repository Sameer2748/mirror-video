/** Show-form languages: Whisper code + file-name initials + region. Keep in sync with presets.LANGS. */
export type LangOpt = { id: string; asr: string; region: string };

export const LANGS: LangOpt[] = [
  { id: "IT", asr: "it", region: "Italy" },
  { id: "US", asr: "en", region: "United States" },
  { id: "UK", asr: "en", region: "United Kingdom" },
  { id: "DE", asr: "de", region: "Germany" },
  { id: "FR", asr: "fr", region: "France" },
  { id: "JA", asr: "ja", region: "Japan" },
  { id: "ES", asr: "es", region: "Spain" },
  { id: "PT", asr: "pt", region: "Portugal" },
  { id: "BR", asr: "pt", region: "Brazil" },
  { id: "HI", asr: "hi", region: "India" },
  { id: "KO", asr: "ko", region: "Korea" },
  { id: "ZH", asr: "zh", region: "China" },
  { id: "AR", asr: "ar", region: "Arabic" },
  { id: "NL", asr: "nl", region: "Netherlands" },
  { id: "PL", asr: "pl", region: "Poland" },
  { id: "TR", asr: "tr", region: "Turkey" },
  { id: "RU", asr: "ru", region: "Russia" },
];

export function langLabel(o: LangOpt) {
  return `${o.asr} (${o.region})`;
}

export function pickLang(idOrAsr: string, fallback: string): LangOpt {
  const raw = (idOrAsr || "").trim();
  const up = raw.toUpperCase();
  const low = raw.toLowerCase();
  return LANGS.find((x) => x.id === up) || LANGS.find((x) => x.asr === low) || LANGS.find((x) => x.id === fallback)!;
}

export function langsFromProfile(prof: { dub_lang?: string; src_lang?: string; labels?: string }) {
  const [dLab, sLab] = String(prof.labels || "").split(",").map((x) => x.trim().toUpperCase());
  const dub = (dLab && LANGS.find((x) => x.id === dLab)) || pickLang(prof.dub_lang || "it", "IT");
  const src = (sLab && LANGS.find((x) => x.id === sLab)) || pickLang(prof.src_lang || "en", "US");
  return { dub, src };
}

export function profileLangs(dub: LangOpt, src: LangOpt) {
  return { dub_lang: dub.asr, src_lang: src.asr, dub_label: dub.id, labels: `${dub.id},${src.id}` };
}
