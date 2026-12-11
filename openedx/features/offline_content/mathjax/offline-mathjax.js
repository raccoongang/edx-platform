// MathJax for offline content archives in one file that loads nothing at run time, so no menu and no speech: TeX and
// AsciiMath input, SVG output with its fonts, assistive MathML. scripts/copy-node-modules.sh builds it.
import {startup} from '@mathjax/src/components/js/startup/init.js';
import {Loader} from '@mathjax/src/js/components/loader.js';
import {OutputUtil} from '@mathjax/src/components/js/output/util.js';
import {SVG} from '@mathjax/src/js/output/svg.js';
import {MathJaxTexFont} from '@mathjax/mathjax-tex-font/js/svg.js';
import {MathJaxMhchemFontExtension} from '@mathjax/mathjax-mhchem-font-extension/js/svg.js';
import '@mathjax/src/components/js/core/core.js';
import '@mathjax/src/components/js/input/tex/tex.js';
import '@mathjax/src/components/js/input/asciimath/asciimath.js';
import '@mathjax/src/components/js/input/tex/extensions/action/action.js';
import '@mathjax/src/components/js/input/tex/extensions/amscd/amscd.js';
import '@mathjax/src/components/js/input/tex/extensions/bbox/bbox.js';
import '@mathjax/src/components/js/input/tex/extensions/boldsymbol/boldsymbol.js';
import '@mathjax/src/components/js/input/tex/extensions/braket/braket.js';
import '@mathjax/src/components/js/input/tex/extensions/bussproofs/bussproofs.js';
import '@mathjax/src/components/js/input/tex/extensions/cancel/cancel.js';
import '@mathjax/src/components/js/input/tex/extensions/cases/cases.js';
import '@mathjax/src/components/js/input/tex/extensions/centernot/centernot.js';
import '@mathjax/src/components/js/input/tex/extensions/color/color.js';
import '@mathjax/src/components/js/input/tex/extensions/colortbl/colortbl.js';
import '@mathjax/src/components/js/input/tex/extensions/colorv2/colorv2.js';
import '@mathjax/src/components/js/input/tex/extensions/empheq/empheq.js';
import '@mathjax/src/components/js/input/tex/extensions/enclose/enclose.js';
import '@mathjax/src/components/js/input/tex/extensions/extpfeil/extpfeil.js';
import '@mathjax/src/components/js/input/tex/extensions/gensymb/gensymb.js';
import '@mathjax/src/components/js/input/tex/extensions/html/html.js';
import '@mathjax/src/components/js/input/tex/extensions/mathtools/mathtools.js';
import '@mathjax/src/components/js/input/tex/extensions/mhchem/mhchem.js';
import '@mathjax/src/components/js/input/tex/extensions/noerrors/noerrors.js';
import '@mathjax/src/components/js/input/tex/extensions/physics/physics.js';
import '@mathjax/src/components/js/input/tex/extensions/tagformat/tagformat.js';
import '@mathjax/src/components/js/input/tex/extensions/textcomp/textcomp.js';
import '@mathjax/src/components/js/input/tex/extensions/unicode/unicode.js';
import '@mathjax/src/components/js/input/tex/extensions/upgreek/upgreek.js';
import '@mathjax/src/components/js/input/tex/extensions/verb/verb.js';
import '@mathjax/src/components/js/output/svg/lib/svg.js';
import '@mathjax/src/components/js/a11y/assistive-mml/assistive-mml.js';

// The TeX extensions in this file. They are all in use but color and physics, which redefine \color, \div and \sin,
// and so are used after \require, as in the LMS (where colorv2 gives \color and colortbl takes color's colours).
const EXTENSIONS = [
  'action',
  'amscd',
  'bbox',
  'boldsymbol',
  'braket',
  'bussproofs',
  'cancel',
  'cases',
  'centernot',
  'color',
  'colortbl',
  'colorv2',
  'empheq',
  'enclose',
  'extpfeil',
  'gensymb',
  'html',
  'mathtools',
  'mhchem',
  'noerrors',
  'physics',
  'tagformat',
  'textcomp',
  'unicode',
  'upgreek',
  'verb',
];
const REQUIRED = ['color', 'physics'];
// The packages \require may name: the TeX component's but base (no package of its own) and autoload (it loads files),
// and the extensions.
const PACKAGES = ['ams', 'newcommand', 'textmacros', 'noundefined', 'require', 'configmacros', ...EXTENSIONS];
const FONT = 'mathjax-tex';

MathJaxTexFont.addExtension(MathJaxMhchemFontExtension);
OutputUtil.config('svg', SVG, FONT, MathJaxTexFont);
Loader.preLoaded(
  'loader', 'startup', 'core', 'input/tex', 'input/asciimath', 'output/svg', 'a11y/assistive-mml',
  '[mathjax-mhchem-extension]/svg', ...EXTENSIONS.map((name) => `[tex]/${name}`)
);
Loader.saveVersion('offline-mathjax');
if (MathJax.config.options) {
  delete MathJax.config.options.menuOptions; // set by the assistive MathML for a menu this file does not have
}
// \require loads only the packages in this file.
Object.assign(MathJax.config.tex, {
  packages: ['base', ...PACKAGES.filter((name) => !REQUIRED.includes(name))],
  require: {defaultAllow: false, allow: Object.fromEntries(PACKAGES.map((name) => [name, true]))},
});

OutputUtil.loadFont(startup, 'svg', FONT, true);
