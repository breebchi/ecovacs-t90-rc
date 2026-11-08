import unittest
import numpy as np
import cv2
from unittest.mock import patch
from tools.photo_zone_lab import geometry as g

class GeometryTests(unittest.TestCase):
    def setUp(self):
        self.camera={'width':1000,'height':1000,'K':[[1000,0,500],[0,1000,500],[0,0,1]],'distortion':[0]*5,'id':'analytic','provenance':'synthetic'}
        self.T=np.diag([1.,-1.,-1.,1.]); self.T[:3,3]=[100,200,1000]
    def test_independent_floor(self):
        np.testing.assert_allclose(g.project_floor([[500,500],[600,500],[500,600]],self.camera,self.T),[[100,200],[200,200],[100,100]],atol=1e-9)
    def test_explicit_yaw_and_height_transform(self):
        # Camera body origin [10,20,1000], robot yaw +90 and map offset [100,200].
        robot=np.eye(4); robot[:3,:3]=[[0,-1,0],[1,0,0],[0,0,1]]; robot[:3,3]=[100,200,0]
        mount=np.eye(4); mount[:3,3]=[10,20,180]
        camera_marker=np.diag([1.,-1.,-1.,1.]); camera_marker[:3,3]=[0,0,820]
        T=robot@mount@np.linalg.inv(camera_marker)
        np.testing.assert_allclose(T[:3,3],[80,210,1000],atol=1e-10)
        np.testing.assert_allclose(g.project_floor([[500,500],[600,500],[500,600]],self.camera,T),[[80,210],[80,310],[180,210]],atol=1e-9)

    def test_camera_rejection(self):
        for value in [True,float('nan'),float('inf'),0]:
            c=dict(self.camera,K=[[value,0,500],[0,1000,500],[0,0,1]])
            with self.assertRaises(ValueError): g.validate_camera(c)
        with self.assertRaises(ValueError): g.validate_camera(self.camera,(800,600))
    def test_bad_transform_and_rays(self):
        for T in [np.zeros((4,4)),np.diag([1,1,-1,1]),np.eye(3)]:
            with self.assertRaises(ValueError): g.validate_transform(T)
        with self.assertRaises(ValueError): g.project_floor([[500,500]],self.camera,np.eye(4))
        T=np.eye(4); T[2,3]=100
        with self.assertRaises(ValueError): g.project_floor([[500,500]],self.camera,T)
    def test_horizon_and_pixel_bounds(self):
        T=np.eye(4); T[:3,:3]=[[0,0,1],[0,1,0],[-1,0,0]]; T[2,3]=100
        with self.assertRaisesRegex(ValueError,'horizon'): g.project_floor([[500,500]],self.camera,T)
        for points in [[[-1,500]],[[1000,500]],[[500,1000]]]:
            with self.assertRaises(ValueError): g.project_floor(points,self.camera,self.T)
        with self.assertRaises(ValueError): g.polygon_geometry([[i,i*i] for i in range(257)])

    def test_polygon(self):
        p=[[0,0],[4,0],[4,2],[2,1],[0,2]]
        for vertices in [p,p[::-1]]:
            result=g.polygon_geometry(vertices)
            self.assertEqual(result['polygon_area_mm2'],6)
            self.assertEqual(result['envelope_area_mm2'],8)
            self.assertEqual(result['extra_area_mm2'],2)
        for p in [[[0,0],[4,0],[2,0],[2,2],[0,2]],[[0,0],[1,1],[0,1],[1,0]],[[0,0],[1,0],[2,0]],[[0,0],[1,0],[1,0]],[[0,0],[True,1],[2,0]]]:
            with self.assertRaises(ValueError): g.polygon_geometry(p)
    def test_synthetic_detection(self):
        scene=g.synthetic_scene()
        alignment=g.detect_alignment(scene['image'],scene['camera'],scene['reference'],scene['T_map_robot'])
        points=g.project_floor(scene['pixels'],scene['camera'],alignment['T_map_camera'])
        np.testing.assert_allclose(points,scene['expected_floor'],atol=12)
        self.assertLess(alignment['reprojection_error_px'],2)
    def test_multiple_oblique_orientations(self):
        scene=g.synthetic_scene(); robot=np.array(scene['T_map_robot']); mount=np.array(scene['reference']['T_robot_marker'])
        K=np.array(scene['camera']['K'],float)
        marker=cv2.aruco.generateImageMarker(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_6X6_250),0,600)
        targets=np.array([[1350,-700,0],[1650,-700,0],[1650,-400,0],[1350,-400,0]],float)
        for center in [np.array([-500.,-900.,1200.]),np.array([650.,800.,1500.])]:
            forward=mount[:3,3]-center; forward/=np.linalg.norm(forward)
            right=np.cross(forward,[0,0,1]); right/=np.linalg.norm(right)
            camera_pose=np.eye(4); camera_pose[:3,:3]=np.column_stack([right,np.cross(forward,right),forward]); camera_pose[:3,3]=center
            marker_camera=np.linalg.inv(camera_pose)@mount
            corners=cv2.projectPoints(np.array([[-120,120,0],[120,120,0],[120,-120,0],[-120,-120,0]],float),cv2.Rodrigues(marker_camera[:3,:3])[0],marker_camera[:3,3],K,None)[0].reshape(4,2)
            H=cv2.getPerspectiveTransform(np.array([[0,0],[599,0],[599,599],[0,599]],np.float32),corners.astype(np.float32))
            image=cv2.warpPerspective(marker,H,(1400,1000),borderValue=255)
            inverse=np.linalg.inv(robot@camera_pose)
            pixels=cv2.projectPoints(targets,cv2.Rodrigues(inverse[:3,:3])[0],inverse[:3,3],K,None)[0].reshape(-1,2)
            alignment=g.detect_alignment(image,scene['camera'],scene['reference'],robot)
            np.testing.assert_allclose(g.project_floor(pixels,scene['camera'],alignment['T_map_camera']),targets[:,:2],atol=15)

    def test_duplicate_and_occluded_marker(self):
        scene=g.synthetic_scene()
        duplicate=np.concatenate([scene['image'],scene['image']],axis=1)
        camera=dict(scene['camera'],width=2800)
        with self.assertRaisesRegex(ValueError,'duplicated'): g.detect_alignment(duplicate,camera,scene['reference'],scene['T_map_robot'])
        image=scene['image'].copy(); image[400:600,550:850]=255
        with self.assertRaises(ValueError): g.detect_alignment(image,scene['camera'],scene['reference'],scene['T_map_robot'])

    def test_ambiguous_candidate_rejected(self):
        scene=g.synthetic_scene()
        actual=cv2.solvePnPGeneric
        def ambiguous(*args,**kwargs):
            result=actual(*args,**kwargs)
            altered=result[2][0].copy(); altered[0]+=100
            return result[0],(result[1][0],result[1][0]),(result[2][0],altered)
        # Equal reported residuals with materially different poses must never silently select one.
        real_project=cv2.projectPoints
        first=[None]
        def equal_residual(*args,**kwargs):
            result=real_project(*args,**kwargs)
            if first[0] is None: first[0]=result
            return first[0]
        with patch.object(cv2,'solvePnPGeneric',side_effect=ambiguous), patch.object(cv2,'projectPoints',side_effect=equal_residual):
            with self.assertRaisesRegex(ValueError,'Ambiguous'): g.detect_alignment(scene['image'],scene['camera'],scene['reference'],scene['T_map_robot'])

    def test_missing_and_wrong_marker(self):
        scene=g.synthetic_scene()
        with self.assertRaises(ValueError): g.detect_alignment(np.full_like(scene['image'],255),scene['camera'],scene['reference'],scene['T_map_robot'])
        ref=dict(scene['reference'],marker_id=42)
        with self.assertRaises(ValueError): g.detect_alignment(scene['image'],scene['camera'],ref,scene['T_map_robot'])

class CalibrationTests(unittest.TestCase):
    @staticmethod
    def photos():
        board=g.checkerboard(pixels_per_square=80)
        h,w=board.shape
        K=np.array([[1000.,0,640],[0,1000,480],[0,0,1]])
        # Board outer rectangle includes the white one-square margin.
        outer=np.array([[-25,-25,0],[275,-25,0],[275,200,0],[-25,200,0]],float)
        images=[]
        for r,t in [([.2,.15,0],[-160,-100,600]),([-.25,.2,.1],[-100,-75,650]),([.35,-.2,-.1],[-140,-85,700]),([-.2,-.25,.15],[-75,-125,600]),([.05,.4,-.2],[-125,-75,750]),([-.35,.1,.25],[-150,-110,650]),([.3,.3,-.15],[-120,-100,600]),([-.15,-.35,-.2],[-130,-70,700])]:
            corners=cv2.projectPoints(outer,np.array(r,float),np.array(t,float),K,None)[0].reshape(4,2)
            H=cv2.getPerspectiveTransform(np.array([[0,0],[w-1,0],[w-1,h-1],[0,h-1]],np.float32),corners.astype(np.float32))
            images.append(cv2.warpPerspective(board,H,(1280,960),borderValue=255))
        return images

    def test_calibrate_photos_end_to_end(self):
        profile=g.calibrate_camera(self.photos(),25)
        self.assertGreaterEqual(profile['calibration']['valid_views'],6)
        self.assertLess(profile['calibration']['rms_px'],1)
        self.assertAlmostEqual(profile['K'][0][0],1000,delta=30)
        self.assertAlmostEqual(profile['K'][1][1],1000,delta=30)

    def test_calibration_rejections(self):
        board=g.checkerboard()
        with self.assertRaises(ValueError): g.calibrate_camera([board]*5,25)
        with self.assertRaises(ValueError): g.calibrate_camera([board]*6,25)
        with self.assertRaises(ValueError): g.calibrate_camera([board]*5+[board[:200]],25)
        with self.assertRaises(ValueError): g.calibrate_camera([np.full((100,100),255,np.uint8)]*6,25)

if __name__=='__main__': unittest.main()
