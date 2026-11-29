const tip = document.getElementById('tip');
document.querySelectorAll('.spark .hit').forEach(el => {
  el.addEventListener('mousemove', ev => { tip.hidden = false; tip.textContent = el.dataset.tip;
    tip.style.left = (ev.pageX + 12) + 'px'; tip.style.top = (ev.pageY - 30) + 'px'; el.classList.add('on'); });
  el.addEventListener('mouseleave', () => { tip.hidden = true; el.classList.remove('on'); });
  el.querySelector('title').remove();
});
