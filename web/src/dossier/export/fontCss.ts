import sans from '../fonts/instrument-sans-latin-wdth-normal.woff2?inline';
import mono from '../fonts/jetbrains-mono-latin.woff2?inline';

// Embedded base64 fonts loaded lazily only when ExportModal renders standalone SVG downloads.
export const FONT_CSS = `
@font-face{font-family:"Instrument Sans";src:url(${sans}) format("woff2");font-weight:400 700;font-stretch:75% 100%;font-style:normal}
@font-face{font-family:"JetBrains Mono";src:url(${mono}) format("woff2");font-weight:400 700;font-style:normal}
`;
