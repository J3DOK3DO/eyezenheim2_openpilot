from openpilot.selfdrive.controls.radard import VisionLeadDecel, VISION_DECEL_MIN

DT = 0.05


def vision_lead(d_rel, v_lead, a_lead_k=0.0):
  return {'present': True, 'radar': False, 'dRel': d_rel, 'vLead': v_lead, 'aLeadK': a_lead_k}


def run(est, speeds, v_ego=25.0, d_rel=50.0, a_lead_k=0.0):
  out = None
  for v in speeds:
    out = est.update(vision_lead(d_rel, v, a_lead_k), v_ego)
  return out


def test_braking_lead_reads_its_measured_decel():
  # 22 m/s slowing at 2 m/s^2 while the model says it barely brakes
  out = run(VisionLeadDecel(), [22.0 - 2.0 * i * DT for i in range(30)], a_lead_k=-0.2)
  assert abs(out['aLeadK'] - -2.0) < 0.05


def test_needs_the_whole_window():
  # just after a lead appears the fit isn't used yet
  out = run(VisionLeadDecel(), [22.0 - 2.0 * i * DT for i in range(29)], a_lead_k=-0.2)
  assert out['aLeadK'] == -0.2


def test_never_gentler_than_the_model():
  for speeds in ([20.0] * 30, [20.0 + 1.0 * i * DT for i in range(30)]):  # steady, speeding up
    assert run(VisionLeadDecel(), speeds, a_lead_k=-1.5)['aLeadK'] == -1.5


def test_margin_grows_with_range():
  speeds = [22.0 - 1.0 * i * DT for i in range(30)]  # -1 m/s^2
  assert abs(run(VisionLeadDecel(), speeds, d_rel=20.0)['aLeadK'] - -1.0) < 0.05  # margin 0.7: used
  assert run(VisionLeadDecel(), speeds, d_rel=80.0)['aLeadK'] == 0.0  # margin 1.3: vision noise at range, not used


def test_only_while_closing():
  speeds = [22.0 - 2.0 * i * DT for i in range(30)]
  assert run(VisionLeadDecel(), speeds, v_ego=15.0)['aLeadK'] == 0.0  # lead still faster than us


def test_clipped():
  speeds = [25.0 - 9.0 * i * DT for i in range(30)]
  assert run(VisionLeadDecel(), speeds)['aLeadK'] == VISION_DECEL_MIN


def test_radar_leads_and_new_cars_reset():
  est = VisionLeadDecel()
  run(est, [22.0 - 2.0 * i * DT for i in range(30)])
  radar = dict(vision_lead(50.0, 20.0), radar=True)
  assert est.update(radar, 25.0) is radar and len(est.v_hist) == 0
  run(est, [22.0 - 2.0 * i * DT for i in range(29)])
  out = est.update(vision_lead(80.0, 16.0), 25.0)  # dRel jumped 30 m: a different car, start over
  assert out['aLeadK'] == 0.0 and len(est.v_hist) == 1
