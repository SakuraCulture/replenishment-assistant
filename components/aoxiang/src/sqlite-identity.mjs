import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import {DatabaseSync as NativeDatabase} from 'node:sqlite';

const names = new Map();
function identity(stat) {
  if (!stat.ino) throw new Error('无法识别数据库文件身份');
  return (stat.dev & 0xffffffffn).toString(16) + '-' + stat.ino.toString(16);
}

// A hard link must open the same journal path in the Python and Node VFS.
function canonical(name, options) {
  if (typeof name !== 'string' || name === ':memory:' || name === '') return name;
  const requested = path.resolve(name);
  if (process.platform === 'win32' && requested.startsWith('\\\\')) throw new Error('共享数据库需要唯一写服务');
  if (!options?.readOnly && !fs.existsSync(requested)) {
    try { fs.closeSync(fs.openSync(requested,'wx',0o600)); }
    catch (error) { if (error.code !== 'EEXIST') throw error; }
  }
  const file = fs.realpathSync.native(requested);
  const info = fs.statSync(file,{bigint:true});
  const key = identity(info);
  const root = path.join(process.env.LOCALAPPDATA || os.homedir(),'YoutuanTools','补货助手资源调度');
  if (names.get(root + '/' + key) === file) return file;
  fs.mkdirSync(root,{recursive:true});
  const registry = new NativeDatabase(path.join(root,'file-names.sqlite3'));
  try {
    registry.exec('PRAGMA busy_timeout=5000; CREATE TABLE IF NOT EXISTS names(id TEXT PRIMARY KEY, path TEXT NOT NULL); BEGIN IMMEDIATE');
    const prior = registry.prepare('SELECT path FROM names WHERE id=?').get(key)?.path;
    let result = file;
    if (prior && fs.existsSync(prior) && identity(fs.statSync(prior,{bigint:true})) === key) result = prior;
    else {
      if (info.nlink !== 1n) throw new Error('数据库多个文件名尚未核实正式路径');
      registry.prepare('INSERT OR REPLACE INTO names VALUES(?,?)').run(key,file);
    }
    registry.exec('COMMIT');
    names.set(root + '/' + key,result);
    return result;
  } finally { registry.close(); }
}

export class DatabaseSync extends NativeDatabase {
  constructor(name, options) {
    super(canonical(name,options), options ?? {});
    this.function('host_writer_version',{deterministic:true},()=>1);
    this.traceFile = typeof name === 'string' && name !== ':memory:' ? this.location() : null;
    if (this.traceFile) this.traceIdentity = identity(fs.statSync(this.traceFile,{bigint:true}));
    this.writerStart = null;
    this.firstAttempt = null;
  }
  changeCount() {
    try {
      this.changeCounter ??= this.prepare('SELECT total_changes() AS n');
      return this.changeCounter.get().n;
    } catch { return null; }
  }
  exec(sql) {
    const was=this.isTransaction;
    const entered=Date.now()*1e6;
    const acquiring=!was && /\bBEGIN\s+(IMMEDIATE|EXCLUSIVE)/i.test(sql);
    const before=acquiring ? this.changeCount() : null;
    let succeeded=false;
    try { const result=super.exec(sql);succeeded=true;return result; }
    catch (error) {
      if (acquiring && /locked|busy/i.test(error.message)) this.firstAttempt ??= entered;
      throw error;
    }
    finally {
      if (acquiring && this.isTransaction) {
        const queued=this.firstAttempt ?? entered;
        this.writerStart={submitted_ns:queued,queue_ns:queued,locked_ns:Date.now()*1e6,changes:before};
        this.firstAttempt=null;
      }
      if (this.writerStart && !this.isTransaction) {
        const {changes,...timing}=this.writerStart;
        const finished=Date.now()*1e6;
        const after=this.changeCount();
        const outcome=/\bROLLBACK\b/i.test(sql)?'rollback':'commit';
        this.logInterval({...timing,commit_started_ns:entered,finished_ns:finished,
          changed:changes!==null && after!==null && after!==changes},succeeded?outcome:outcome+'_failed');
        this.writerStart=null;
      }
    }
  }
  logInterval(start,outcome) {
    if (!this.traceFile) return;
    try {
      const root=path.join(process.env.LOCALAPPDATA || os.homedir(),'YoutuanTools','补货助手资源调度','事务时序');
      fs.mkdirSync(root,{recursive:true});
      const dest=path.join(root,process.pid+'.jsonl');
      if (fs.existsSync(dest) && fs.statSync(dest).size>12*1024*1024) fs.renameSync(dest,dest+'.previous');
      fs.appendFileSync(dest,JSON.stringify({...start,outcome,pid:process.pid,runtime:'node',file:this.traceFile,file_id:this.traceIdentity})+'\n');
    } catch {}
  }
}

