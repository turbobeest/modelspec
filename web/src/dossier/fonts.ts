import sans from './fonts/instrument-sans-latin-wdth-normal.woff2?inline';
import mono from './fonts/jetbrains-mono-latin.woff2?inline';

// Embedded base64 fonts used strictly inside standalone exported SVG downloads.
export const FONT_CSS = `
@font-face{font-family:"Instrument Sans";src:url(${sans}) format("woff2");font-weight:400 700;font-stretch:75% 100%;font-style:normal}
@font-face{font-family:"JetBrains Mono";src:url(${mono}) format("woff2");font-weight:400 700;font-style:normal}
`;

// Same-origin font CSS for the live page, complying with Content-Security-Policy: font-src 'self'.
const PAGE_FONT_CSS = `
@font-face{font-family:"Instrument Sans";src:url("/fonts/instrument-sans-latin-wdth-normal.woff2") format("woff2");font-weight:400 700;font-stretch:75% 100%;font-style:normal;font-display:swap}
@font-face{font-family:"JetBrains Mono";src:url("/fonts/jetbrains-mono-latin.woff2") format("woff2");font-weight:400 700;font-style:normal;font-display:swap}
`;

export async function installFonts() {
  try {
    const style = document.createElement('style');
    style.textContent = PAGE_FONT_CSS;
    document.head.append(style);
    if (typeof document.fonts?.load === 'function') {
      await Promise.allSettled(
        ['400 14px', '500 14px', '600 14px', '700 14px'].flatMap((f) => [
          document.fonts.load(`${f} "Instrument Sans"`),
          document.fonts.load(`${f} "JetBrains Mono"`),
        ]),
      );
    }
  } catch {
    // Never block app rendering if a browser restricts font loading.
  }
}
