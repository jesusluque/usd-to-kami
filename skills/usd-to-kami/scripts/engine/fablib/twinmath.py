"""Portable transcendental functions for the twin scripts: bit-identical in Python and JavaScript.

Python's math.sin (the platform libm) and JavaScript's Math.sin (V8's fdlibm port, other engines their own) may differ
in the last bit. A twin whose state is sensitive to its history (an XPBD cable with contacts, a chaotic pendulum)
amplifies that until the two runtimes disagree visibly. The generated scripts therefore carry their own sin, cos, exp,
log, pow, tanh, asin, acos, atan, written with nothing but + - * / and sqrt (IEEE 754 correctly rounded in both
languages; neither CPython nor V8 fuses a*b+c) and floor (exact). The algorithms are fdlibm's (Sun Microsystems,
1993: kernel polynomials, Cody-Waite range reduction), accurate to ~1 ulp; for |x| > ~1.6e6 rad the trig reduction
loses accuracy but stays deterministic.

    PY_MATH, JS_MATH     the helper source added to a generated script (functions _msin, _mcos, ...)
    MAP                  twin API name -> helper name (used by twincode.emit and the cable solver)

The text of both versions is kept line-for-line parallel: the same operations in the same order.
"""

MAP = {"sin": "_msin", "cos": "_mcos", "exp": "_mexp", "log": "_mlog", "pow": "_mpow", "tanh": "_mtanh",
       "asin": "_masin", "acos": "_macos", "atan": "_matan"}

PY_MATH = '''
def _mfin(x):
    return x - x == 0


def _mred(x):
    n = floor(x * 0.6366197723675814 + 0.5)
    r = x - n * 1.5707963267341256
    t = r
    w = n * 6.077100506303966e-11
    r = t - w
    w = n * 2.0222662487959506e-21 - ((t - r) - w)
    y0 = r - w
    y1 = (r - y0) - w
    q = n - 4.0 * floor(n * 0.25)
    return [y0, y1, q]


def _mks(x, y):
    z = x * x
    v = z * x
    r = 0.00833333333332249 + z * (-0.0001984126982985795 + z * (2.7557313707070068e-06 + z * (-2.5050760253406863e-08 + z * 1.58969099521155e-10)))
    return x - ((z * (0.5 * y - v * r) - y) - v * -0.16666666666666632)


def _mkc(x, y):
    z = x * x
    r = z * (0.0416666666666666 + z * (-0.001388888888887411 + z * (2.480158728947673e-05 + z * (-2.7557314351390663e-07 + z * (2.087572321298175e-09 + z * -1.1359647557788195e-11)))))
    hz = 0.5 * z
    w = 1.0 - hz
    return w + (((1.0 - w) - hz) + (z * r - x * y))


def _msin(x):
    if not _mfin(x):
        return nan
    a = _mred(x)
    if a[2] == 0:
        return _mks(a[0], a[1])
    if a[2] == 1:
        return _mkc(a[0], a[1])
    if a[2] == 2:
        return -_mks(a[0], a[1])
    return -_mkc(a[0], a[1])


def _mcos(x):
    if not _mfin(x):
        return nan
    a = _mred(x)
    if a[2] == 0:
        return _mkc(a[0], a[1])
    if a[2] == 1:
        return -_mks(a[0], a[1])
    if a[2] == 2:
        return -_mkc(a[0], a[1])
    return _mks(a[0], a[1])


def _mp2(k):
    p = 1.0
    b = 2.0
    m = k
    if m < 0:
        m = -m
    while m > 0:
        h = floor(m * 0.5)
        if m - 2.0 * h > 0:
            p = p * b
        m = h
        if m > 0:
            b = b * b
    if k < 0:
        return 1.0 / p
    return p


def _mscale(y, k):
    while k > 1000:
        y = y * 1.0715086071862673e+301
        k = k - 1000.0
    while k < -1000:
        y = y * 9.332636185032189e-302
        k = k + 1000.0
    return y * _mp2(k)


def _mexp(x):
    if x != x:
        return nan
    x = min(x, 700.0)
    if x < -745.2:
        return 0.0
    k = floor(x * 1.4426950408889634 + 0.5)
    hi = x - k * 0.6931471803691238
    lo = k * 1.9082149292705877e-10
    r = hi - lo
    t = r * r
    c = r - t * (0.16666666666666602 + t * (-0.0027777777777015593 + t * (6.613756321437934e-05 + t * (-1.6533902205465252e-06 + t * 4.1381367970572385e-08))))
    y = 1.0 - ((lo - (r * c) / (2.0 - c)) - hi)
    return _mscale(y, k)


def _mlog(x):
    if x != x:
        return nan
    x = max(x, 1e-300)
    if x - x != 0:
        return x
    k = 0.0
    while x >= 1.157920892373162e+77:
        x = x * 8.636168555094445e-78
        k = k + 256.0
    while x < 8.636168555094445e-78:
        x = x * 1.157920892373162e+77
        k = k - 256.0
    while x >= 65536.0:
        x = x * 1.52587890625e-05
        k = k + 16.0
    while x < 1.52587890625e-05:
        x = x * 65536.0
        k = k - 16.0
    while x >= 2.0:
        x = x * 0.5
        k = k + 1.0
    while x < 1.0:
        x = x * 2.0
        k = k - 1.0
    if x > 1.4142135623730951:
        x = x * 0.5
        k = k + 1.0
    f = x - 1.0
    s = f / (2.0 + f)
    z = s * s
    w = z * z
    t1 = w * (0.3999999999940942 + w * (0.22222198432149784 + w * 0.15313837699209373))
    t2 = z * (0.6666666666666735 + w * (0.2857142874366239 + w * (0.1818357216161805 + w * 0.14798198605116586)))
    R = t2 + t1
    hfsq = 0.5 * f * f
    return k * 0.6931471803691238 - ((hfsq - (s * (hfsq + R) + k * 1.9082149292705877e-10)) - f)


def _mipow(a, m):
    p = 1.0
    b = a
    while m > 0:
        h = floor(m * 0.5)
        if m - 2.0 * h > 0:
            p = p * b
        m = h
        if m > 0:
            b = b * b
    return p


def _mpow(a, b):
    if a != a or b != b:
        return nan
    if b == 0:
        return 1.0
    r = nan
    if floor(b) == b and b <= 1024 and b >= -1024:
        if b > 0:
            r = _mipow(a, b)
        elif a != 0:
            r = 1.0 / _mipow(a, -b)
    elif a > 0:
        r = _mexp(b * _mlog(a))
    elif a == 0 and b > 0:
        r = 0.0
    if not _mfin(r):
        return nan
    return r


def _mtanh(x):
    if x != x:
        return nan
    a = x
    if a < 0:
        a = -a
    if a < 3.725290298461914e-09:
        return x
    if a > 22.0:
        r = 1.0
    elif a < 0.55:
        z = a * a
        sh = a + a * z * (0.16666666666666666 + z * (0.008333333333333333 + z * (0.0001984126984126984 + z * (2.7557319223985893e-06 + z * (2.505210838544172e-08 + z * (1.6059043836821613e-10 + z * 7.647163731819816e-13))))))
        r = sh / sqrt(1.0 + sh * sh)
    else:
        r = 1.0 - 2.0 / (_mexp(2.0 * a) + 1.0)
    if x < 0:
        return -r
    return r


def _matan(x):
    if x != x:
        return nan
    neg = x < 0
    if neg:
        x = -x
    if x > 7.378697629483821e+19:
        r = 1.5707963267948966
        if neg:
            return -r
        return r
    i = -1
    if x >= 0.4375:
        if x < 1.1875:
            if x < 0.6875:
                i = 0
                x = (2.0 * x - 1.0) / (2.0 + x)
            else:
                i = 1
                x = (x - 1.0) / (x + 1.0)
        elif x < 2.4375:
            i = 2
            x = (x - 1.5) / (1.0 + 1.5 * x)
        else:
            i = 3
            x = -1.0 / x
    elif x < 3.725290298461914e-09:
        if neg:
            return -x
        return x
    z = x * x
    w = z * z
    s1 = z * (0.3333333333333293 + w * (0.14285714272503466 + w * (0.09090887133436507 + w * (0.06661073137387531 + w * (0.049768779946159324 + w * 0.016285820115365782)))))
    s2 = w * (-0.19999999999876483 + w * (-0.11111110405462356 + w * (-0.0769187620504483 + w * (-0.058335701337905735 + w * -0.036531572744216916))))
    if i < 0:
        r = x - x * (s1 + s2)
    elif i == 0:
        r = 0.4636476090008061 - ((x * (s1 + s2) - 2.2698777452961687e-17) - x)
    elif i == 1:
        r = 0.7853981633974483 - ((x * (s1 + s2) - 3.061616997868383e-17) - x)
    elif i == 2:
        r = 0.982793723247329 - ((x * (s1 + s2) - 1.3903311031230998e-17) - x)
    else:
        r = 1.5707963267948966 - ((x * (s1 + s2) - 6.123233995736766e-17) - x)
    if neg:
        return -r
    return r


def _masin(x):
    if x != x:
        return nan
    x = min(max(x, -1.0), 1.0)
    if x == 1:
        return 1.5707963267948966
    if x == -1:
        return -1.5707963267948966
    return _matan(x / sqrt((1.0 - x) * (1.0 + x)))


def _macos(x):
    if x != x:
        return nan
    x = min(max(x, -1.0), 1.0)
    if x == -1:
        return 3.141592653589793
    return 2.0 * _matan(sqrt((1.0 - x) / (1.0 + x)))
'''

JS_MATH = '''
function _mfin(x) { return x - x == 0; }

function _mred(x) {
  const n = floor(x * 0.6366197723675814 + 0.5);
  let r = x - n * 1.5707963267341256;
  const t = r;
  let w = n * 6.077100506303966e-11;
  r = t - w;
  w = n * 2.0222662487959506e-21 - ((t - r) - w);
  const y0 = r - w;
  const y1 = (r - y0) - w;
  const q = n - 4.0 * floor(n * 0.25);
  return [y0, y1, q];
}

function _mks(x, y) {
  const z = x * x;
  const v = z * x;
  const r = 0.00833333333332249 + z * (-0.0001984126982985795 + z * (2.7557313707070068e-06 + z * (-2.5050760253406863e-08 + z * 1.58969099521155e-10)));
  return x - ((z * (0.5 * y - v * r) - y) - v * -0.16666666666666632);
}

function _mkc(x, y) {
  const z = x * x;
  const r = z * (0.0416666666666666 + z * (-0.001388888888887411 + z * (2.480158728947673e-05 + z * (-2.7557314351390663e-07 + z * (2.087572321298175e-09 + z * -1.1359647557788195e-11)))));
  const hz = 0.5 * z;
  const w = 1.0 - hz;
  return w + (((1.0 - w) - hz) + (z * r - x * y));
}

function _msin(x) {
  if (!_mfin(x)) { return nan; }
  const a = _mred(x);
  if (a[2] == 0) { return _mks(a[0], a[1]); }
  if (a[2] == 1) { return _mkc(a[0], a[1]); }
  if (a[2] == 2) { return -_mks(a[0], a[1]); }
  return -_mkc(a[0], a[1]);
}

function _mcos(x) {
  if (!_mfin(x)) { return nan; }
  const a = _mred(x);
  if (a[2] == 0) { return _mkc(a[0], a[1]); }
  if (a[2] == 1) { return -_mks(a[0], a[1]); }
  if (a[2] == 2) { return -_mkc(a[0], a[1]); }
  return _mks(a[0], a[1]);
}

function _mp2(k) {
  let p = 1.0;
  let b = 2.0;
  let m = k;
  if (m < 0) { m = -m; }
  while (m > 0) {
    const h = floor(m * 0.5);
    if (m - 2.0 * h > 0) { p = p * b; }
    m = h;
    if (m > 0) { b = b * b; }
  }
  if (k < 0) { return 1.0 / p; }
  return p;
}

function _mscale(y, k) {
  while (k > 1000) { y = y * 1.0715086071862673e+301; k = k - 1000.0; }
  while (k < -1000) { y = y * 9.332636185032189e-302; k = k + 1000.0; }
  return y * _mp2(k);
}

function _mexp(x) {
  if (x != x) { return nan; }
  x = min(x, 700.0);
  if (x < -745.2) { return 0.0; }
  const k = floor(x * 1.4426950408889634 + 0.5);
  const hi = x - k * 0.6931471803691238;
  const lo = k * 1.9082149292705877e-10;
  const r = hi - lo;
  const t = r * r;
  const c = r - t * (0.16666666666666602 + t * (-0.0027777777777015593 + t * (6.613756321437934e-05 + t * (-1.6533902205465252e-06 + t * 4.1381367970572385e-08))));
  const y = 1.0 - ((lo - (r * c) / (2.0 - c)) - hi);
  return _mscale(y, k);
}

function _mlog(x) {
  if (x != x) { return nan; }
  x = max(x, 1e-300);
  if (x - x != 0) { return x; }
  let k = 0.0;
  while (x >= 1.157920892373162e+77) { x = x * 8.636168555094445e-78; k = k + 256.0; }
  while (x < 8.636168555094445e-78) { x = x * 1.157920892373162e+77; k = k - 256.0; }
  while (x >= 65536.0) { x = x * 1.52587890625e-05; k = k + 16.0; }
  while (x < 1.52587890625e-05) { x = x * 65536.0; k = k - 16.0; }
  while (x >= 2.0) { x = x * 0.5; k = k + 1.0; }
  while (x < 1.0) { x = x * 2.0; k = k - 1.0; }
  if (x > 1.4142135623730951) { x = x * 0.5; k = k + 1.0; }
  const f = x - 1.0;
  const s = f / (2.0 + f);
  const z = s * s;
  const w = z * z;
  const t1 = w * (0.3999999999940942 + w * (0.22222198432149784 + w * 0.15313837699209373));
  const t2 = z * (0.6666666666666735 + w * (0.2857142874366239 + w * (0.1818357216161805 + w * 0.14798198605116586)));
  const R = t2 + t1;
  const hfsq = 0.5 * f * f;
  return k * 0.6931471803691238 - ((hfsq - (s * (hfsq + R) + k * 1.9082149292705877e-10)) - f);
}

function _mipow(a, m) {
  let p = 1.0;
  let b = a;
  while (m > 0) {
    const h = floor(m * 0.5);
    if (m - 2.0 * h > 0) { p = p * b; }
    m = h;
    if (m > 0) { b = b * b; }
  }
  return p;
}

function _mpow(a, b) {
  if (a != a || b != b) { return nan; }
  if (b == 0) { return 1.0; }
  let r = nan;
  if (floor(b) == b && b <= 1024 && b >= -1024) {
    if (b > 0) { r = _mipow(a, b); }
    else if (a != 0) { r = 1.0 / _mipow(a, -b); }
  }
  else if (a > 0) { r = _mexp(b * _mlog(a)); }
  else if (a == 0 && b > 0) { r = 0.0; }
  if (!_mfin(r)) { return nan; }
  return r;
}

function _mtanh(x) {
  if (x != x) { return nan; }
  let a = x;
  if (a < 0) { a = -a; }
  if (a < 3.725290298461914e-09) { return x; }
  let r = 1.0;
  if (a > 22.0) { r = 1.0; }
  else if (a < 0.55) {
    const z = a * a;
    const sh = a + a * z * (0.16666666666666666 + z * (0.008333333333333333 + z * (0.0001984126984126984 + z * (2.7557319223985893e-06 + z * (2.505210838544172e-08 + z * (1.6059043836821613e-10 + z * 7.647163731819816e-13))))));
    r = sh / sqrt(1.0 + sh * sh);
  }
  else { r = 1.0 - 2.0 / (_mexp(2.0 * a) + 1.0); }
  if (x < 0) { return -r; }
  return r;
}

function _matan(x) {
  if (x != x) { return nan; }
  const neg = x < 0;
  if (neg) { x = -x; }
  if (x > 7.378697629483821e+19) {
    if (neg) { return -1.5707963267948966; }
    return 1.5707963267948966;
  }
  let i = -1;
  if (x >= 0.4375) {
    if (x < 1.1875) {
      if (x < 0.6875) { i = 0; x = (2.0 * x - 1.0) / (2.0 + x); }
      else { i = 1; x = (x - 1.0) / (x + 1.0); }
    }
    else if (x < 2.4375) { i = 2; x = (x - 1.5) / (1.0 + 1.5 * x); }
    else { i = 3; x = -1.0 / x; }
  }
  else if (x < 3.725290298461914e-09) {
    if (neg) { return -x; }
    return x;
  }
  const z = x * x;
  const w = z * z;
  const s1 = z * (0.3333333333333293 + w * (0.14285714272503466 + w * (0.09090887133436507 + w * (0.06661073137387531 + w * (0.049768779946159324 + w * 0.016285820115365782)))));
  const s2 = w * (-0.19999999999876483 + w * (-0.11111110405462356 + w * (-0.0769187620504483 + w * (-0.058335701337905735 + w * -0.036531572744216916))));
  let r = 0.0;
  if (i < 0) { r = x - x * (s1 + s2); }
  else if (i == 0) { r = 0.4636476090008061 - ((x * (s1 + s2) - 2.2698777452961687e-17) - x); }
  else if (i == 1) { r = 0.7853981633974483 - ((x * (s1 + s2) - 3.061616997868383e-17) - x); }
  else if (i == 2) { r = 0.982793723247329 - ((x * (s1 + s2) - 1.3903311031230998e-17) - x); }
  else { r = 1.5707963267948966 - ((x * (s1 + s2) - 6.123233995736766e-17) - x); }
  if (neg) { return -r; }
  return r;
}

function _masin(x) {
  if (x != x) { return nan; }
  x = min(max(x, -1.0), 1.0);
  if (x == 1) { return 1.5707963267948966; }
  if (x == -1) { return -1.5707963267948966; }
  return _matan(x / sqrt((1.0 - x) * (1.0 + x)));
}

function _macos(x) {
  if (x != x) { return nan; }
  x = min(max(x, -1.0), 1.0);
  if (x == -1) { return 3.141592653589793; }
  return 2.0 * _matan(sqrt((1.0 - x) / (1.0 + x)));
}
'''
