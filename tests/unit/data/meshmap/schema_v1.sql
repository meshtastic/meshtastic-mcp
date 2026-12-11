-- SPDX-FileCopyrightText: Meshtastic contributors
-- SPDX-License-Identifier: GPL-3.0-only
-- Copy of meshtasticd's MeshMap schema v1, the only migration (src/modules/Native/MeshMapModule.cpp, MIGRATIONS).
CREATE TABLE rx_frame(
  rx_time_ms INTEGER NOT NULL,
  sender INTEGER NOT NULL,
  destination INTEGER NOT NULL,
  packet_id INTEGER NOT NULL,
  channel_hash INTEGER,
  hop_start INTEGER,
  hop_limit INTEGER,
  relay_byte INTEGER,
  next_hop_byte INTEGER,
  want_ack INTEGER NOT NULL DEFAULT 0,
  via_mqtt INTEGER NOT NULL DEFAULT 0,
  transport INTEGER NOT NULL DEFAULT 0,
  snr REAL,
  rssi INTEGER,
  size INTEGER NOT NULL,
  airtime_ms INTEGER,
  portnum INTEGER,
  our_action INTEGER NOT NULL DEFAULT 0,
  decoded INTEGER NOT NULL DEFAULT 0,
  payload BLOB);
CREATE INDEX rx_frame_packet ON rx_frame(sender, packet_id);
CREATE INDEX rx_frame_time ON rx_frame(rx_time_ms);
CREATE TABLE rx_corrupt(
  rx_time_ms INTEGER NOT NULL,
  size INTEGER NOT NULL,
  snr REAL,
  rssi INTEGER,
  airtime_ms INTEGER,
  error INTEGER NOT NULL /*RadioLib state*/,
  header_valid INTEGER /*1 valid LoRa header, 0 header error, NULL unknown*/,
  raw BLOB /*the whole frame as read, PacketHeader included; NULL when header_valid = 0*/);
CREATE INDEX rx_corrupt_time ON rx_corrupt(rx_time_ms);
CREATE TABLE node(
  nodenum INTEGER PRIMARY KEY,
  first_heard INTEGER NOT NULL,
  last_heard INTEGER NOT NULL,
  role INTEGER,
  hw_model INTEGER,
  mobility INTEGER NOT NULL DEFAULT 0,
  mobility_conf REAL);
CREATE TABLE link(
  src INTEGER NOT NULL,
  dst INTEGER NOT NULL,
  evidence INTEGER NOT NULL,
  first_seen INTEGER NOT NULL,
  last_seen INTEGER NOT NULL,
  samples INTEGER NOT NULL DEFAULT 0,
  snr_avg REAL,
  snr_var REAL,
  successes INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (src, dst, evidence)) WITHOUT ROWID;
CREATE INDEX link_dst ON link(dst);
CREATE TABLE remote_report(
  rx_time_ms INTEGER NOT NULL,
  sender INTEGER NOT NULL,
  destination INTEGER NOT NULL,
  packet_id INTEGER NOT NULL,
  request_id INTEGER NOT NULL DEFAULT 0,
  portnum INTEGER NOT NULL,
  payload BLOB NOT NULL);
CREATE INDEX remote_report_packet ON remote_report(sender, packet_id);
CREATE INDEX remote_report_time ON remote_report(rx_time_ms);
CREATE TABLE route_hop(
  sender INTEGER NOT NULL,
  packet_id INTEGER NOT NULL,
  rx_time_ms INTEGER NOT NULL,
  direction INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  nodenum INTEGER,
  snr_q4 INTEGER,
  PRIMARY KEY (sender, packet_id, rx_time_ms, direction, idx)) WITHOUT ROWID;
CREATE INDEX route_hop_node ON route_hop(nodenum);
CREATE INDEX route_hop_time ON route_hop(rx_time_ms);
CREATE TABLE position(
  nodenum INTEGER NOT NULL,
  rx_time INTEGER NOT NULL,
  latitude_i INTEGER NOT NULL,
  longitude_i INTEGER NOT NULL,
  altitude INTEGER,
  precision_bits INTEGER);
CREATE INDEX position_node ON position(nodenum, rx_time);
CREATE TABLE session(
  started_at INTEGER NOT NULL,
  our_nodenum INTEGER NOT NULL,
  firmware TEXT NOT NULL,
  region INTEGER NOT NULL,
  modem_preset INTEGER,
  frequency_mhz REAL,
  bandwidth_khz REAL NOT NULL,
  spread_factor INTEGER NOT NULL,
  coding_rate INTEGER NOT NULL,
  preamble_symbols INTEGER NOT NULL);
CREATE INDEX session_time ON session(started_at);
CREATE TABLE nodedb(
  nodenum INTEGER PRIMARY KEY,
  updated_at INTEGER NOT NULL,
  last_heard INTEGER,
  long_name TEXT,
  short_name TEXT,
  hw_model INTEGER,
  role INTEGER,
  hops_away INTEGER,
  next_hop INTEGER,
  snr REAL,
  via_mqtt INTEGER NOT NULL,
  heard_rf INTEGER NOT NULL);
CREATE INDEX nodedb_heard ON nodedb(last_heard);
