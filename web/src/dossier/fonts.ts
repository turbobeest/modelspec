import sans from './fonts/instrument-sans-latin-wdth-normal.woff2?inline';
import mono from './fonts/jetbrains-mono-latin.woff2?inline';

// One copy of each font, used by the page and embedded in every exported SVG.
export const FONT_CSS = `
@font-face{font-family:"Instrument Sans";src:url(${sans}) format("woff2");font-weight:400 700;font-stretch:75% 100%;font-style:normal}
@font-face{font-family:"JetBrains Mono";src:url(${mono}) format("woff2");font-weight:400 700;font-style:normal}
`;

export async function installFonts() {
  const style = document.createElement('style');
  style.textContent = FONT_CSS;
  document.head.append(style);
  await Promise.all(
    ['400 14px', '500 14px', '600 14px', '700 14px'].flatMap((f) => [
      document.fonts.load(`${f} "Instrument Sans"`),
      document.fonts.load(`${f} "JetBrains Mono"`),
    ]),
  );
}
