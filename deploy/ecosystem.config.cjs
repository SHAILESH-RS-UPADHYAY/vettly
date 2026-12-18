// pm2 runs Vettly from here: pm2 start deploy/ecosystem.config.cjs
const path = require('path');
const root = path.join(__dirname, '..');

module.exports = {
  apps: [{
    name: 'vettly',
    cwd: path.join(root, 'backend'), // the backend modules import each other by plain name
    script: path.join(root, '.venv/bin/uvicorn'),
    interpreter: 'none',
    // uvicorn reads the secrets itself: in pm2's env, `pm2 save` would copy them into its dump file
    args: [
      'main:app', '--host', '127.0.0.1', '--port', '8001', '--workers', '1',
      '--proxy-headers', '--forwarded-allow-ips', '127.0.0.1',
      '--env-file', path.join(root, '.env.production'),
    ],
    env: { HOSTED: '1' }, // also set here, so a gap in .env.production can't open the shared profile
    max_memory_restart: '400M',
    kill_timeout: 10000, // lets an answer that is still streaming finish on reload
  }],
};
