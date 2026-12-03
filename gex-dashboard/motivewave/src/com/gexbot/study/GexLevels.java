package com.gexbot.study;

import java.awt.Color;
import java.awt.Font;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

import com.motivewave.platform.sdk.common.DataContext;
import com.motivewave.platform.sdk.common.DataSeries;
import com.motivewave.platform.sdk.common.Defaults;
import com.motivewave.platform.sdk.common.FontInfo;
import com.motivewave.platform.sdk.common.PathInfo;
import com.motivewave.platform.sdk.common.desc.FontDescriptor;
import com.motivewave.platform.sdk.common.desc.IntegerDescriptor;
import com.motivewave.platform.sdk.common.desc.PathDescriptor;
import com.motivewave.platform.sdk.common.desc.StringDescriptor;
import com.motivewave.platform.sdk.draw.Line;
import com.motivewave.platform.sdk.study.Study;
import com.motivewave.platform.sdk.study.StudyHeader;

/**
 * Plots gamma exposure levels (zero-gamma flip, call wall, put wall and the biggest GEX strikes)
 * pulled from the GEX dashboard server (python3 server.py) running on this machine.
 */
@StudyHeader(
    namespace = "com.gexbot",
    id = "GEX_LEVELS",
    name = "GEX Levels",
    label = "GEX",
    desc = "Zero-gamma flip, call wall, put wall and top GEX strikes from the local GEX dashboard server",
    menu = "GEX",
    overlay = true,
    studyOverlay = true,
    supportsBarUpdates = true)
public class GexLevels extends Study
{
  static final String SERVER = "server", SYMBOL = "symbol", DTE = "dte", TOP = "top", REFRESH = "refresh";
  static final String FLIP = "flipPath", CALL = "callPath", PUT = "putPath", POS = "posPath", NEG = "negPath", MOVE = "movePath", FONT = "font";

  /** One fetched snapshot of levels. */
  static final class Levels {
    Double flip, callWall, putWall, moveHigh, moveLow;
    final List<double[]> strikes = new ArrayList<>(); // {strike, netGex}
    String error, computedAt = "";
  }

  private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(4)).build();
  private ScheduledExecutorService timer;
  private volatile Levels levels;
  private volatile Levels drawn;
  private volatile double lastPrice = Double.NaN;
  private volatile String instrument;

  @Override
  public void initialize(Defaults defaults)
  {
    var sd = createSD();
    var tab = sd.addTab("General");

    var src = tab.addGroup("Source");
    src.addRow(new StringDescriptor(SERVER, "Dashboard URL", "http://127.0.0.1:8050"));
    src.addRow(new StringDescriptor(SYMBOL, "Instrument (AUTO, ES, NQ, SPY, QQQ, SPX, NDX)", "AUTO"));
    src.addRow(new StringDescriptor(DTE, "Max days to expiry (0, 1, 7, 45, all)", "45"));
    src.addRow(new IntegerDescriptor(TOP, "GEX 1-N strikes to plot", 10, 0, 30, 1));
    src.addRow(new IntegerDescriptor(REFRESH, "Refresh (seconds)", 60, 15, 3600, 15));

    var lines = tab.addGroup("Lines");
    lines.addRow(new PathDescriptor(FLIP, "HVL (zero gamma)", defaults.getYellow(), 2.0f, null, true, false, true));
    lines.addRow(new PathDescriptor(CALL, "Call resistance", defaults.getRed(), 2.0f, null, true, false, true));
    lines.addRow(new PathDescriptor(PUT, "Put support", defaults.getGreen(), 2.0f, null, true, false, true));
    lines.addRow(new PathDescriptor(MOVE, "1D max / min", defaults.getGrey(), 1.0f, new float[] {5, 4}, true, false, true));
    lines.addRow(new PathDescriptor(POS, "Positive GEX strike", defaults.getBlue(), 1.0f, new float[] {2, 3}, true, false, true));
    lines.addRow(new PathDescriptor(NEG, "Negative GEX strike", defaults.getOrange(), 1.0f, new float[] {2, 3}, true, false, true));
    lines.addRow(new FontDescriptor(FONT, "Label font", defaults.getFont(), defaults.getTextColor(), true));
  }

  @Override
  public void onLoad(Defaults defaults)
  {
    restartTimer();
  }

  @Override
  public void onSettingsUpdated(DataContext ctx)
  {
    levels = null;
    drawn = null;
    restartTimer();
    super.onSettingsUpdated(ctx);
  }

  @Override
  public void destroy()
  {
    if (timer != null) timer.shutdownNow();
    super.destroy();
  }

  @Override
  protected void calculateValues(DataContext ctx)
  {
    track(ctx);
    if (levels == null) fetch(); // first load: fetch inline so levels show without waiting for a tick
    draw(ctx);
  }

  @Override
  public void onBarUpdate(DataContext ctx)
  {
    track(ctx);
    if (levels != drawn) {
      draw(ctx);
      notifyRedraw();
    }
  }

  private void track(DataContext ctx)
  {
    DataSeries s = ctx.getDataSeries();
    if (s != null && s.size() > 0) {
      lastPrice = s.getClose(s.size() - 1);
    }
    instrument = resolveInstrument(ctx);
  }

  private String resolveInstrument(DataContext ctx)
  {
    String set = getSettings().getString(SYMBOL, "AUTO").trim().toUpperCase(Locale.ROOT);
    if (!set.isEmpty() && !set.equals("AUTO")) return set;
    String sym = "";
    try { sym = ctx.getInstrument().getSymbol(); } catch (Exception ignored) {}
    sym = sym == null ? "" : sym.toUpperCase(Locale.ROOT).replaceAll("^[/@$]", "");
    if (sym.startsWith("MNQ") || sym.startsWith("NQ")) return "NQ";
    if (sym.startsWith("MES") || sym.startsWith("ES")) return "ES";
    for (String s : new String[] {"SPY", "QQQ", "SPX", "NDX"}) if (sym.startsWith(s)) return s;
    return "ES";
  }

  private void restartTimer()
  {
    if (timer != null) timer.shutdownNow();
    int secs = Math.max(15, getSettings().getInteger(REFRESH, 60));
    timer = Executors.newSingleThreadScheduledExecutor(r -> {
      Thread t = new Thread(r, "gex-levels");
      t.setDaemon(true);
      return t;
    });
    timer.scheduleWithFixedDelay(this::fetch, secs, secs, TimeUnit.SECONDS);
  }

  private void fetch()
  {
    String inst = instrument;
    if (inst == null) return;
    var s = getSettings();
    String base = s.getString(SERVER, "http://127.0.0.1:8050").replaceAll("/+$", "");
    String url = base + "/api/levels?inst=" + inst + "&dte=" + s.getString(DTE, "45").trim()
        + "&top=" + s.getInteger(TOP, 10);
    // ES/NQ: send the chart's price so levels are scaled to this exact contract
    if (!Double.isNaN(lastPrice) && (inst.equals("ES") || inst.equals("NQ")))
      url += "&px=" + Math.round(lastPrice);
    Levels l = new Levels();
    try {
      var req = HttpRequest.newBuilder(URI.create(url)).timeout(Duration.ofSeconds(30)).GET().build();
      String body = http.send(req, HttpResponse.BodyHandlers.ofString()).body();
      for (String line : body.split("\n")) {
        int eq = line.indexOf('=');
        if (eq < 0) continue;
        String k = line.substring(0, eq).trim(), v = line.substring(eq + 1).trim();
        if (k.equals("flip")) l.flip = Double.parseDouble(v);
        else if (k.equals("call_wall")) l.callWall = Double.parseDouble(v);
        else if (k.equals("move_high")) l.moveHigh = Double.parseDouble(v);
        else if (k.equals("move_low")) l.moveLow = Double.parseDouble(v);
        else if (k.equals("put_wall")) l.putWall = Double.parseDouble(v);
        else if (k.equals("computed_at")) l.computedAt = v;
        else if (k.equals("error")) l.error = v;
        else if (k.equals("strike")) {
          String[] p = v.split(",");
          l.strikes.add(new double[] {Double.parseDouble(p[0]), Double.parseDouble(p[1])});
        }
      }
    }
    catch (Exception e) {
      l.error = "GEX server not reachable at " + base + " (" + e.getClass().getSimpleName() + ")";
    }
    if (l.error != null) System.err.println("[GEX Levels] " + l.error);
    // keep the last good levels on a failed refresh
    if (l.error == null || levels == null) levels = l;
  }

  private void draw(DataContext ctx)
  {
    Levels l = levels;
    DataSeries series = ctx.getDataSeries();
    if (l == null || series == null || series.size() == 0) return;
    drawn = l;
    var s = getSettings();
    FontInfo fi = s.getFont(FONT);
    Font font = fi != null ? fi.getFont() : null;
    long t0 = series.getStartTime(0), t1 = series.getStartTime(series.size() - 1);

    clearFigures();
    for (int n = 0; n < l.strikes.size(); n++) {
      double[] k = l.strikes.get(n);
      if (same(k[0], l.callWall) || same(k[0], l.putWall)) continue;
      add(t0, t1, k[0], s.getPath(k[1] >= 0 ? POS : NEG), "GEX " + (n + 1) + " " + px(k[0]) + " (" + fmt(k[1]) + ")", font);
    }
    if (l.moveHigh != null) add(t0, t1, l.moveHigh, s.getPath(MOVE), "1D max " + px(l.moveHigh), font);
    if (l.moveLow != null) add(t0, t1, l.moveLow, s.getPath(MOVE), "1D min " + px(l.moveLow), font);
    if (l.putWall != null && same(l.putWall, l.callWall)) {
      add(t0, t1, l.callWall, s.getPath(CALL), "Call resistance & put support " + px(l.callWall), font);
    } else {
      if (l.callWall != null) add(t0, t1, l.callWall, s.getPath(CALL), "Call resistance " + px(l.callWall), font);
      if (l.putWall != null) add(t0, t1, l.putWall, s.getPath(PUT), "Put support " + px(l.putWall), font);
    }
    if (l.flip != null) add(t0, t1, l.flip, s.getPath(FLIP), "HVL " + px(l.flip), font);
  }

  private void add(long t0, long t1, double price, PathInfo path, String label, Font font)
  {
    if (path == null || !path.isEnabled()) return;
    Line line = new Line(t0, price, t1, price, path);
    line.setExtendRightBounds(true);
    line.setExtendLeftBounds(true);
    if (font != null) line.setText(label, font);
    addFigure(line);
  }

  private static boolean same(double a, Double b) { return b != null && Math.abs(a - b) < 1e-6; }

  private static String px(double v) { return String.format(Locale.US, v >= 1000 ? "%.0f" : "%.2f", v); }

  private static String fmt(double x)
  {
    double a = Math.abs(x);
    String s = a >= 1e9 ? String.format(Locale.US, "%.2fB", a / 1e9)
        : a >= 1e6 ? String.format(Locale.US, "%.0fM", a / 1e6) : String.format(Locale.US, "%.0fK", a / 1e3);
    return (x < 0 ? "-$" : "+$") + s;
  }
}
