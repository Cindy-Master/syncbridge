const error = new URLSearchParams(location.search).get('error');
if (error) {
  document.querySelector('h1').textContent = '无法启动对话台';
  document.querySelector('p').textContent = error;
}
