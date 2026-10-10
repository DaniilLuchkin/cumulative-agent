// Geometry evidence complements axe and human screenshot review.
() => {
  const scope = document.querySelector('dialog[open]') || document;
  const visible = el => {
    const rect = el.getBoundingClientRect(), style = getComputedStyle(el);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  };
  const overflowing = [...scope.querySelectorAll('button,input,textarea,select,a')]
    .filter(visible).filter(el => {
      const r = el.getBoundingClientRect();
      return r.bottom > 0 && r.top < innerHeight && (r.left < -1 || r.right > innerWidth + 1);
    }).map(el => ({selector: el.id ? '#' + el.id : el.className, text: el.getAttribute('aria-label') || el.textContent.slice(0, 80)}));
  const alignments = [...scope.querySelectorAll('.project-task-list')].filter(visible).map(list => {
    const titles = [...list.querySelectorAll('.task-card:not(.task-subtask) .task-title')].filter(visible);
    const lefts = titles.map(el => el.getBoundingClientRect().left);
    const draft = list.parentElement.querySelector('.project-draft');
    const draftLeft = draft?.getBoundingClientRect().left + parseFloat(getComputedStyle(draft).paddingLeft);
    return {project: list.getAttribute('aria-label'), spread: lefts.length ? Math.max(...lefts) - Math.min(...lefts) : 0,
      draftDelta: lefts.length ? Math.abs(lefts[0] - draftLeft) : 0};
  });
  const main = document.querySelector('.main-content');
  const styles = getComputedStyle(document.body);
  const rgba = value => value.match(/[\d.]+/g)?.map(Number) || [0, 0, 0, 0];
  const luminance = color => color.slice(0, 3).map(value => {
    value /= 255;
    return value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4;
  }).reduce((sum, value, index) => sum + value * [.2126, .7152, .0722][index], 0);
  const contrast = (a, b) => {
    const values = [luminance(rgba(a)), luminance(rgba(b))].sort((x, y) => y - x);
    return Math.floor((values[0] + .05) / (values[1] + .05) * 100) / 100;
  };
  const background = el => {
    for (let parent = el; parent; parent = parent.parentElement) {
      const color = getComputedStyle(parent).backgroundColor;
      if ((rgba(color)[3] ?? 1) === 1) return color;
    }
    return styles.backgroundColor;
  };
  // Current monochrome controls use opaque colors; text contrast is audited by axe.
  const controlContrast = [...scope.querySelectorAll('.project-compose,.completion-toggle:not(:disabled),.project-options:not(:disabled),.task-options:not(:disabled),#open-settings')]
    .filter(visible).map(el => {
      const isDraft = el.matches('.project-compose');
      const style = getComputedStyle(el, isDraft ? '::before' : null);
      const circle = isDraft || el.matches('.completion-toggle');
      const hasFill = (rgba(style.backgroundColor)[3] ?? 1) > 0;
      const foreground = circle ? (hasFill ? style.backgroundColor : style.borderTopColor) : style.color;
      const backdrop = background(circle ? el.parentElement : el);
      return {selector: el.id ? '#' + el.id : el.className, ratio: contrast(foreground, backdrop)};
    });
  return {
    viewport: {width: innerWidth, height: innerHeight},
    documentOverflow: document.documentElement.scrollWidth > innerWidth + 1,
    contentOverflow: main.scrollWidth > main.clientWidth + 1,
    overflowing, alignments, controlContrast,
    theme: document.body.dataset.theme,
    tokens: Object.fromEntries(['--bg','--surface','--text','--muted','--line','--accent'].map(name => [name, styles.getPropertyValue(name).trim()])),
  };
}
