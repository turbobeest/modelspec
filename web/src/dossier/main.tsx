import { createRoot } from 'react-dom/client';
import './index.css';
import { App } from './App';
import { installFonts } from './fonts';

await installFonts();
createRoot(document.getElementById('root')!).render(<App />);
